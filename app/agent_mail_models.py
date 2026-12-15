"""PostgreSQL schema for explicitly provisioned project mailboxes.

No routes or automatic grants. Alembic owns the production schema.
"""

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.session_store import Base


class Mailbox(Base):
    __tablename__ = "agent_mailboxes"

    project: Mapped[str] = mapped_column(String(100), primary_key=True)
    last_sequence: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)

    __table_args__ = (
        CheckConstraint("last_sequence >= 0", name="ck_mailbox_sequence"),
    )


class MailboxGrant(Base):
    __tablename__ = "agent_mailbox_grants"

    project: Mapped[str] = mapped_column(
        ForeignKey("agent_mailboxes.project"), primary_key=True
    )
    principal: Mapped[str] = mapped_column(String(128), primary_key=True)
    can_read: Mapped[bool] = mapped_column(Boolean, nullable=False)
    can_send: Mapped[bool] = mapped_column(Boolean, nullable=False)


class MailMessage(Base):
    __tablename__ = "agent_mail_messages"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    thread_id: Mapped[str] = mapped_column(String(36), nullable=False)
    reply_to: Mapped[str | None] = mapped_column(ForeignKey("agent_mail_messages.id"))
    sender: Mapped[str] = mapped_column(ForeignKey("agent_mailboxes.project"), nullable=False)
    recipient: Mapped[str] = mapped_column(ForeignKey("agent_mailboxes.project"), nullable=False)
    principal: Mapped[str] = mapped_column(String(128), nullable=False)
    request_key: Mapped[str] = mapped_column(String(128), nullable=False)
    sequence: Mapped[int] = mapped_column(BigInteger, nullable=False)
    subject: Mapped[str] = mapped_column(String(200), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    priority: Mapped[str] = mapped_column(String(2), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ack_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        UniqueConstraint("sender", "request_key", name="uq_agent_mail_request"),
        UniqueConstraint("recipient", "sequence", name="uq_agent_mail_sequence"),
        CheckConstraint("sequence > 0", name="ck_agent_mail_sequence"),
        CheckConstraint("sender <> recipient", name="ck_agent_mail_distinct_projects"),
        CheckConstraint("priority IN ('P0', 'P1', 'P2', 'P3')", name="ck_agent_mail_priority"),
        CheckConstraint("ack_at IS NULL OR read_at IS NOT NULL", name="ck_agent_mail_ack"),
        Index("ix_agent_mail_thread", "thread_id"),
    )
