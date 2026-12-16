"""Durable project mail. Internal service; no implicit transport or grants."""

from datetime import UTC, datetime
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent_mail_models import Mailbox, MailboxGrant, MailMessage

_PROJECT = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$"
_KEY = r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$"
_ID = r"^[0-9a-f]{32}$"


class MailDenied(Exception):
    """No authorized access to the requested mailbox or message."""


class MailConflict(Exception):
    """A request key already describes different content or authority."""


class MailActor(BaseModel):
    """Trusted adapter input, never a caller-supplied identity object."""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")
    principal: str = Field(min_length=1, max_length=128, pattern=_KEY)
    project: str = Field(pattern=_PROJECT)


class SendMail(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")
    recipient: str = Field(pattern=_PROJECT)
    request_key: str = Field(pattern=_KEY)
    subject: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=16000)
    priority: Literal["P0", "P1", "P2", "P3"] = "P2"
    reply_to: str | None = Field(default=None, pattern=_ID)

    @field_validator("subject", "body")
    @classmethod
    def validate_text(cls, value: str) -> str:
        if not value.strip() or "\x00" in value:
            raise ValueError("Mail text must be nonempty and contain no NUL")
        return value


class MailView(BaseModel):
    """Message projection without private grant or idempotency metadata."""

    model_config = ConfigDict(frozen=True, from_attributes=True)
    id: str
    thread_id: str
    reply_to: str | None
    sender: str
    recipient: str
    sequence: int
    subject: str
    body: str
    priority: str
    created_at: datetime
    read_at: datetime | None
    ack_at: datetime | None


class MailSummary(BaseModel):
    """Bounded notification projection; never contains message text or IDs."""

    model_config = ConfigDict(frozen=True)
    project: str
    unread: int
    senders: tuple[str, ...]
    senders_truncated: bool


class MailStore:
    """One durable owner; a committed message is itself the inbox record.

    All sends serialize on both mailbox rows, in sorted project order.
    A recipient cursor cannot skip a late commit with a lower sequence.
    Grant rows are locked through the transaction; revocation must update
    the same rows. Only trusted adapters may construct MailActor.
    """

    def __init__(self, session_maker: async_sessionmaker[AsyncSession]) -> None:
        self._sm = session_maker

    @staticmethod
    async def _authorize(
        session: AsyncSession, actor: MailActor, *, send: bool = False
    ) -> None:
        result = await session.execute(
            select(MailboxGrant)
            .where(
                MailboxGrant.project == actor.project,
                MailboxGrant.principal == actor.principal,
            )
            .with_for_update()
        )
        grant = result.scalar_one_or_none()
        if grant is None or not (grant.can_send if send else grant.can_read):
            raise MailDenied("Mailbox access denied")

    async def send(self, actor: MailActor, request: SendMail) -> MailView:
        if actor.project == request.recipient:
            raise MailDenied("Mail requires distinct projects")
        async with self._sm.begin() as session:
            result = await session.execute(
                select(Mailbox)
                .where(Mailbox.project.in_([actor.project, request.recipient]))
                .order_by(Mailbox.project)
                .with_for_update()
            )
            boxes = {row.project: row for row in result.scalars()}
            await self._authorize(session, actor, send=True)
            if request.reply_to is not None:
                # A replay must not bypass a newly revoked read grant.
                await self._authorize(session, actor)
            if set(boxes) != {actor.project, request.recipient}:
                raise MailDenied("Mailbox access denied")

            result_existing = await session.execute(
                select(MailMessage).where(
                    MailMessage.sender == actor.project,
                    MailMessage.request_key == request.request_key,
                )
            )
            existing = result_existing.scalar_one_or_none()
            if existing is not None:
                if (
                    existing.principal != actor.principal
                    or existing.recipient != request.recipient
                    or existing.subject != request.subject
                    or existing.body != request.body
                    or existing.priority != request.priority
                    or existing.reply_to != request.reply_to
                ):
                    raise MailConflict("Request key already used")
                return MailView.model_validate(existing)

            message_id = uuid4().hex
            thread_id = message_id
            if request.reply_to is not None:
                parent = await session.get(MailMessage, request.reply_to)
                if (
                    parent is None
                    or parent.recipient != actor.project
                    or parent.sender != request.recipient
                ):
                    raise MailDenied("Reply target unavailable")
                thread_id = parent.thread_id

            box = boxes[request.recipient]
            box.last_sequence += 1
            message = MailMessage()
            message.id = message_id
            message.thread_id = thread_id
            message.reply_to = request.reply_to
            message.sender = actor.project
            message.recipient = request.recipient
            message.principal = actor.principal
            message.request_key = request.request_key
            message.sequence = box.last_sequence
            message.subject = request.subject
            message.body = request.body
            message.priority = request.priority
            session.add(message)
            await session.flush()
            await session.refresh(message)
            return MailView.model_validate(message)

    async def inbox(
        self, actor: MailActor, *, after_sequence: int = 0, limit: int = 50
    ) -> list[MailView]:
        if (
            type(after_sequence) is not int
            or not 0 <= after_sequence <= 2**63 - 1
            or type(limit) is not int
            or not 1 <= limit <= 100
        ):
            raise ValueError("Invalid inbox cursor or limit")
        async with self._sm.begin() as session:
            await self._authorize(session, actor)
            result = await session.execute(
                select(MailMessage)
                .where(
                    MailMessage.recipient == actor.project,
                    MailMessage.sequence > after_sequence,
                )
                .order_by(MailMessage.sequence)
                .limit(limit)
            )
            return [MailView.model_validate(row) for row in result.scalars()]

    async def open_message(self, actor: MailActor, message_id: str) -> MailView:
        """Read a participating project's message without acknowledging it."""
        async with self._sm.begin() as session:
            await self._authorize(session, actor)
            result = await session.execute(
                select(MailMessage).where(
                    MailMessage.id == message_id,
                    or_(
                        MailMessage.sender == actor.project,
                        MailMessage.recipient == actor.project,
                    ),
                )
            )
            message = result.scalar_one_or_none()
            if message is None:
                raise MailDenied("Message unavailable")
            return MailView.model_validate(message)

    async def unread_summary(
        self, actor: MailActor, *, sender_limit: int = 5
    ) -> MailSummary:
        """One snapshot of unread mail; a denied or failed query is not zero.

        Aggregate before limiting the sender projection. Both the exact count
        and bounded sender list are derived from the same SQL statement, so
        concurrent sends/read receipts cannot make them internally inconsistent.
        """
        if type(sender_limit) is not int or not 1 <= sender_limit <= 10:
            raise ValueError("Invalid mail sender limit")
        async with self._sm.begin() as session:
            await self._authorize(session, actor)
            grouped = (
                select(
                    MailMessage.sender.label("sender"),
                    func.count().label("unread"),
                )
                .where(
                    MailMessage.recipient == actor.project,
                    MailMessage.read_at.is_(None),
                )
                .group_by(MailMessage.sender)
                .subquery()
            )
            result = await session.execute(
                select(
                    grouped.c.sender,
                    func.sum(grouped.c.unread).over().label("total_unread"),
                    func.count().over().label("total_senders"),
                )
                .order_by(grouped.c.unread.desc(), grouped.c.sender)
                .limit(sender_limit)
            )
            rows = result.all()
            return MailSummary(
                project=actor.project,
                unread=int(rows[0].total_unread) if rows else 0,
                senders=tuple(row.sender for row in rows),
                senders_truncated=bool(rows and rows[0].total_senders > sender_limit),
            )

    async def acknowledge(
        self, actor: MailActor, message_id: str, *, read_only: bool = False
    ) -> MailView:
        """Explicit recipient read/ack. Repeated calls preserve timestamps."""
        async with self._sm.begin() as session:
            await self._authorize(session, actor)
            result = await session.execute(
                select(MailMessage)
                .where(MailMessage.id == message_id, MailMessage.recipient == actor.project)
                .with_for_update()
            )
            message = result.scalar_one_or_none()
            if message is None:
                raise MailDenied("Message unavailable")
            now = datetime.now(UTC)
            if message.read_at is None:
                message.read_at = now
            if not read_only and message.ack_at is None:
                message.ack_at = now
            await session.flush()
            return MailView.model_validate(message)
