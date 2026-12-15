"""Mailbox contract and actual PostgreSQL migration/transaction regressions."""

import asyncio
import importlib.util
import os
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.engine.url import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agent_mail import MailActor, MailConflict, MailDenied, MailStore, SendMail
from app.agent_mail_models import Mailbox, MailboxGrant, MailMessage
from examples.mcp_client_remote.fleet.postgres_client import PostgresClient, QueryIsolationError

A = MailActor(principal="actor-a", project="project-a")
B = MailActor(principal="actor-b", project="project-b")
C = MailActor(principal="actor-c", project="project-c")


def request(key="key-1", **changes):
    values = dict(recipient=B.project, request_key=key, subject="Review", body="Please review")
    values.update(changes)
    return SendMail(**values)


@pytest.mark.parametrize(
    "changes",
    [
        {"recipient": "../other"},
        {"request_key": "  "},
        {"subject": " "},
        {"body": "\x00"},
        {"body": "a" * 16001},
        {"priority": "P9"},
        {"reply_to": "not-an-id"},
        {"sender": "forged"},
    ],
)
def test_send_input_rejects_bad_fields(changes):
    with pytest.raises(ValidationError):
        request(**changes)


def _upgrade(conn):
    path = Path(__file__).resolve().parents[1] / "alembic/versions/007_agent_mail.py"
    spec = importlib.util.spec_from_file_location("mail_revision", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.down_revision == "006_agent_events_attempt_null"
    with Operations.context(MigrationContext.configure(conn)):
        module.upgrade()
        with pytest.raises(RuntimeError, match="preserve mailbox data"):
            module.downgrade()


@pytest_asyncio.fixture
async def mail_db():
    # Use only the dedicated disposable CI PostgreSQL instance; never a
    # configured production DATABASE_URL. A unique schema isolates each test.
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
            session.add_all([Mailbox(project=actor.project) for actor in (A, B, C)])
        async with maker.begin() as session:
            session.add_all([
                MailboxGrant(project=actor.project, principal=actor.principal,
                             can_read=True, can_send=True)
                for actor in (A, B, C)
            ])
        yield maker
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await admin.dispose()


@pytest.mark.asyncio
async def test_request_reply_and_restart(mail_db):
    first = await MailStore(mail_db).send(A, request())
    restarted = MailStore(mail_db)
    incoming = await restarted.inbox(B)
    assert incoming == [first]
    assert incoming[0].read_at is None and incoming[0].ack_at is None
    reply = await restarted.send(
        B, request("reply", recipient=A.project, reply_to=first.id, body="Done")
    )
    assert reply.thread_id == first.thread_id
    assert (await restarted.inbox(A))[0] == reply
    assert not await restarted.inbox(C)
    assert not await restarted.inbox(B, after_sequence=first.sequence)
    assert "principal" not in first.model_dump()


@pytest.mark.asyncio
async def test_concurrent_idempotency_and_conflict(mail_db):
    store = MailStore(mail_db)
    results = await asyncio.gather(*(store.send(A, request()) for _ in range(8)))
    assert len({message.id for message in results}) == 1
    assert len(await store.inbox(B)) == 1
    with pytest.raises(MailConflict):
        await store.send(A, request(body="Different"))
    with pytest.raises(MailConflict):
        await store.send(A, request(recipient=C.project))
    assert not await store.inbox(C)


@pytest.mark.asyncio
async def test_scope_and_reply_denials(mail_db):
    store = MailStore(mail_db)
    first = await store.send(A, request())
    forged = MailActor(principal=C.principal, project=B.project)
    with pytest.raises(MailDenied):
        await store.inbox(forged)
    with pytest.raises(MailDenied):
        await store.send(forged, request("forged", recipient=A.project))
    with pytest.raises(MailDenied):
        await store.acknowledge(A, first.id)
    with pytest.raises(MailDenied):
        await store.send(C, request("foreign", recipient=A.project, reply_to=first.id))
    with pytest.raises(MailDenied):
        await store.send(B, request("wrong", recipient=C.project, reply_to=first.id))
    async with mail_db.begin() as session:
        grant = await session.get(MailboxGrant, (B.project, B.principal))
        grant.can_read = False
    with pytest.raises(MailDenied):
        await store.inbox(B)
    with pytest.raises(MailDenied):
        await store.send(B, request("read-oracle", recipient=A.project, reply_to=first.id))


@pytest.mark.asyncio
async def test_concurrent_sequence_and_ack(mail_db):
    store = MailStore(mail_db)
    results = await asyncio.gather(*(
        store.send(A if i % 2 else C, request(f"msg-{i}")) for i in range(12)
    ))
    assert sorted(row.sequence for row in results) == list(range(1, 13))
    cursor = 0
    received = []
    while page := await store.inbox(B, after_sequence=cursor, limit=3):
        received.extend(row.sequence for row in page)
        cursor = page[-1].sequence
    assert received == list(range(1, 13))
    target = results[0].id
    read = await store.acknowledge(B, target, read_only=True)
    assert read.read_at is not None and read.ack_at is None
    acks = await asyncio.gather(*(store.acknowledge(B, target) for _ in range(5)))
    assert len({item.ack_at for item in acks}) == 1
    assert acks[0].ack_at is not None and acks[0].read_at == read.read_at
    async with mail_db() as session:
        records = (await session.execute(select(MailMessage))).scalars().all()
        assert len(records) == 12


@pytest.mark.asyncio
async def test_failed_reply_does_not_consume_sequence(mail_db):
    store = MailStore(mail_db)
    with pytest.raises(MailDenied):
        await store.send(A, request(reply_to=uuid4().hex))
    first = await store.send(A, request())
    assert first.sequence == 1


@pytest.mark.asyncio
async def test_generic_sql_login_cannot_read_private_mail(mail_db):
    # All credentials/data here are generated for the disposable Fleet CI DB.
    # No production URL, role or table is modified.
    raw = make_url(os.environ["FLEET_TEST_PG_DSN"]).set(drivername="postgresql")
    assert raw.database == "fleet_test"
    role = "mail_reader_" + uuid4().hex
    password = uuid4().hex
    dsn = raw.set(username=role, password=password).render_as_string(hide_password=False)
    admin_dsn = raw.render_as_string(hide_password=False)
    first = await MailStore(mail_db).send(A, request(body="Synthetic private message"))
    async with mail_db() as session:
        schema = (await session.execute(text("SELECT current_schema()"))).scalar_one()
    assert schema.startswith("mail_test_")
    admin = await asyncpg.connect(admin_dsn)
    reader = PostgresClient(dsn, require_isolated_role=True)
    privileged = PostgresClient(admin_dsn, require_isolated_role=True)
    raw_reader = None
    created = False
    try:
        async with admin.transaction():
            await admin.execute(f"CREATE ROLE {role} LOGIN PASSWORD '{password}'")
            await admin.execute(f'GRANT USAGE ON SCHEMA "{schema}" TO {role}')
            await admin.execute(f'CREATE TABLE "{schema}".public_status (state text)')
            await admin.execute(f"""INSERT INTO "{schema}".public_status VALUES ('ready')""")
            await admin.execute(f'GRANT SELECT ON "{schema}".public_status TO {role}')
        created = True
        assert (await reader.health())["query_isolation"] == "restricted_login_acl_checked"
        assert await reader.execute(f'SELECT state FROM "{schema}".public_status') == [
            {"state": "ready"}
        ]
        for sql in (
            f'SELECT * FROM "{schema}".agent_mail_messages',
            f'SELECT body FROM "{schema}"."agent_mail_messages"',
            f'WITH m AS (SELECT * FROM "{schema}".agent_mail_messages) SELECT * FROM m',
            f'SELECT * FROM "{schema}".agent_mailbox_grants',
            f'SELECT * FROM "{schema}".agent_mailboxes',
        ):
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await reader.execute(sql)
        # PostgreSQL itself enforces these restrictions outside the wrapper.
        raw_reader = await asyncpg.connect(dsn)
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await raw_reader.fetch(f'SELECT body FROM "{schema}".agent_mail_messages')
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await raw_reader.execute("SET ROLE postgres")
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await reader.execute("SELECT set_config('role', 'postgres', true)")
        with pytest.raises(QueryIsolationError):
            await privileged.execute("SELECT 1")

        # A dangerous ACL change must invalidate an already warmed pool.
        await admin.execute(f'GRANT SELECT (body) ON "{schema}".agent_mail_messages TO {role}')
        with pytest.raises(QueryIsolationError):
            await reader.execute("SELECT 1")
        await admin.execute(f'REVOKE SELECT (body) ON "{schema}".agent_mail_messages FROM {role}')
        assert await reader.execute("SELECT 1 AS ok") == [{"ok": 1}]

        # A view can read its owner's data; reject generic user views rather
        # than accepting an apparently safe direct-table ACL alone.
        await admin.execute(
            f'CREATE VIEW "{schema}".mail_alias AS '
            f'SELECT body FROM "{schema}".agent_mail_messages'
        )
        await admin.execute(f'GRANT SELECT ON "{schema}".mail_alias TO {role}')
        with pytest.raises(QueryIsolationError):
            await reader.health()
        await admin.execute(f'REVOKE SELECT ON "{schema}".mail_alias FROM {role}')
        await admin.execute(
            f'CREATE FUNCTION "{schema}".mail_definer() RETURNS text '
            f'LANGUAGE sql SECURITY DEFINER AS $$ '
            f'SELECT body FROM "{schema}".agent_mail_messages LIMIT 1 $$'
        )
        with pytest.raises(QueryIsolationError):
            await reader.health()
        await admin.execute(
            f'REVOKE EXECUTE ON FUNCTION "{schema}".mail_definer() FROM PUBLIC'
        )
        assert await reader.execute("SELECT 1 AS ok") == [{"ok": 1}]
        await admin.execute(f"GRANT pg_read_all_data TO {role}")
        with pytest.raises(QueryIsolationError):
            await reader.execute("SELECT 1")
        await admin.execute(f"REVOKE pg_read_all_data FROM {role}")
        assert (await MailStore(mail_db).inbox(B))[0].id == first.id
    finally:
        if raw_reader is not None:
            await raw_reader.close()
        await reader.close()
        await privileged.close()
        try:
            if created:
                async with admin.transaction():
                    await admin.execute(f"DROP OWNED BY {role}")
                    await admin.execute(f"DROP ROLE {role}")
        finally:
            await admin.close()
