"""Operator-only Agent Mail grant provisioning (#1202).

Pure validation tests run everywhere. The PostgreSQL test uses only the
dedicated disposable Fleet CI database, mirroring tests/test_agent_mail.py.
"""

import os
import sys
from unittest.mock import AsyncMock
from uuid import uuid4

import asyncpg
import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.engine.url import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agent_mail import MailActor, MailDenied, MailStore, SendMail
from app.agent_mail_models import Mailbox, MailboxGrant
from scripts.provision_agent_mail_grant import (
    GrantProvisioningError,
    _main,
    provision_grant,
)
from tests.test_agent_mail import A, B, _upgrade, request

NEW_PROJECT = "project-provisioned"
NEW_PRINCIPAL = "provisioned-actor-1"


@pytest.mark.parametrize(
    ("project", "principal", "can_read", "can_send"),
    [
        ("../other", "actor-1", True, True),
        ("project-ok", "bad principal", True, True),
        ("project-ok", "actor-1", False, False),
        ("project-ok", "actor-1", 1, True),
    ],
)
async def test_provision_grant_validates_before_database_access(
    project, principal, can_read, can_send
):
    # Validation must fire without touching the connection at all.
    conn = AsyncMock()
    with pytest.raises(GrantProvisioningError):
        await provision_grant(
            conn, project=project, principal=principal, can_read=can_read, can_send=can_send
        )
    conn.fetchval.assert_not_awaited()
    conn.transaction.assert_not_called()


def test_cli_refuses_without_operator_connection(monkeypatch, capsys):
    monkeypatch.delenv("MCP_MAIL_PROVISION_ADMIN_DSN", raising=False)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "provision_agent_mail_grant.py",
            "--provision",
            "--project",
            NEW_PROJECT,
            "--principal",
            NEW_PRINCIPAL,
            "--can-read",
        ],
    )
    import asyncio

    assert asyncio.run(_main()) == 1
    assert "MAIL_GRANT_PROVISION_REFUSED" in capsys.readouterr().out


@pytest_asyncio.fixture
async def provision_db():
    raw = os.getenv("FLEET_TEST_PG_DSN")
    if not raw:
        pytest.skip("Dedicated Fleet PostgreSQL not configured")
    url = make_url(raw).set(drivername="postgresql+asyncpg")
    assert url.database == "fleet_test", "Use only the dedicated Fleet test database"
    schema = "mail_test_" + uuid4().hex
    admin = create_async_engine(url)
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    try:
        async with admin.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        async with engine.begin() as conn:
            await conn.run_sync(_upgrade)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker.begin() as session:
            session.add_all([Mailbox(project=actor.project) for actor in (A, B)])
        async with maker.begin() as session:
            session.add_all(
                [
                    MailboxGrant(
                        project=actor.project, principal=actor.principal,
                        can_read=True, can_send=True,
                    )
                    for actor in (A, B)
                ]
            )
        yield maker
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await admin.dispose()


@pytest.mark.asyncio
async def test_operator_provisions_new_mailbox_and_grant(provision_db):
    raw = make_url(os.environ["FLEET_TEST_PG_DSN"]).set(drivername="postgresql")
    assert raw.database == "fleet_test"
    async with provision_db() as session:
        schema = (await session.execute(text("SELECT current_schema()"))).scalar_one()
    assert schema.startswith("mail_test_")
    admin = await asyncpg.connect(raw.render_as_string(hide_password=False))
    try:
        assert (
            await provision_grant(
                admin, schema=schema, project=NEW_PROJECT, principal=NEW_PRINCIPAL,
                can_read=True, can_send=True,
            )
            is True
        )
        # Identical replay is a deterministic no-op, not a conflict.
        assert (
            await provision_grant(
                admin, schema=schema, project=NEW_PROJECT, principal=NEW_PRINCIPAL,
                can_read=True, can_send=True,
            )
            is False
        )
        # A capability change for an existing grant is refused, unmutated.
        with pytest.raises(GrantProvisioningError, match="different capabilities"):
            await provision_grant(
                admin, schema=schema, project=NEW_PROJECT, principal=NEW_PRINCIPAL,
                can_read=True, can_send=False,
            )
        row = await admin.fetchrow(
            f'SELECT can_read, can_send FROM "{schema}".agent_mailbox_grants '
            "WHERE project=$1 AND principal=$2",
            NEW_PROJECT,
            NEW_PRINCIPAL,
        )
        assert row["can_read"] is True and row["can_send"] is True

        # The provisioned grant is usable through the real store, both ways.
        store = MailStore(provision_db)
        sent = await store.send(
            A,
            SendMail(
                recipient=NEW_PROJECT, request_key="provisioned-1",
                subject="Provisioned", body="Hello",
            ),
        )
        actor = MailActor(principal=NEW_PRINCIPAL, project=NEW_PROJECT)
        assert (await store.inbox(actor))[0] == sent
        assert (await store.unread_summary(actor)).unread == 1

        # A second principal for an existing mailbox gets read-only access.
        assert (
            await provision_grant(
                admin, schema=schema, project=A.project, principal="second-actor",
                can_read=True, can_send=False,
            )
            is True
        )
        with pytest.raises(MailDenied):
            await store.send(
                MailActor(principal="second-actor", project=A.project),
                request("read-only-denied", recipient=B.project),
            )
    finally:
        await admin.close()
