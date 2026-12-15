"""Add explicitly provisioned project mailboxes and durable message receipts."""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "007_agent_mail"
down_revision: str | None = "006_agent_events_attempt_null"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "agent_mailboxes",
        sa.Column("project", sa.String(100), primary_key=True),
        sa.Column("last_sequence", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("last_sequence >= 0", name="ck_mailbox_sequence"),
    )
    op.create_table(
        "agent_mailbox_grants",
        sa.Column("project", sa.String(100), sa.ForeignKey("agent_mailboxes.project"),
                  primary_key=True),
        sa.Column("principal", sa.String(128), primary_key=True),
        sa.Column("can_read", sa.Boolean(), nullable=False),
        sa.Column("can_send", sa.Boolean(), nullable=False),
    )
    op.create_table(
        "agent_mail_messages",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("thread_id", sa.String(36), nullable=False),
        sa.Column("reply_to", sa.String(36), sa.ForeignKey("agent_mail_messages.id")),
        sa.Column("sender", sa.String(100), sa.ForeignKey("agent_mailboxes.project"),
                  nullable=False),
        sa.Column("recipient", sa.String(100), sa.ForeignKey("agent_mailboxes.project"),
                  nullable=False),
        sa.Column("principal", sa.String(128), nullable=False),
        sa.Column("request_key", sa.String(128), nullable=False),
        sa.Column("sequence", sa.BigInteger(), nullable=False),
        sa.Column("subject", sa.String(200), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("priority", sa.String(2), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("read_at", sa.DateTime(timezone=True)),
        sa.Column("ack_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("sender", "request_key", name="uq_agent_mail_request"),
        sa.UniqueConstraint("recipient", "sequence", name="uq_agent_mail_sequence"),
        sa.CheckConstraint("sequence > 0", name="ck_agent_mail_sequence"),
        sa.CheckConstraint("sender <> recipient", name="ck_agent_mail_distinct_projects"),
        sa.CheckConstraint("priority IN ('P0', 'P1', 'P2', 'P3')", name="ck_agent_mail_priority"),
        sa.CheckConstraint("ack_at IS NULL OR read_at IS NOT NULL", name="ck_agent_mail_ack"),
    )
    op.create_index("ix_agent_mail_thread", "agent_mail_messages", ["thread_id"])


def downgrade() -> None:
    # Old code ignores these additive tables. Roll back the binary rather than
    # deleting a mailbox or its history; a destructive downgrade is unsupported.
    raise RuntimeError("Agent mail downgrade is unsupported; preserve mailbox data")
