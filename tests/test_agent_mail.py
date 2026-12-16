"""Mailbox contract and actual PostgreSQL migration/transaction regressions."""

import asyncio
import importlib.util
import os
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import asyncpg
import httpx
import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.fastmcp import FastMCP
from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.engine.url import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agent_mail import MailActor, MailConflict, MailDenied, MailStore, SendMail
from app.agent_mail_models import Mailbox, MailboxGrant, MailMessage
from examples.mcp_client_remote.fleet.postgres_client import PostgresClient, QueryIsolationError
from examples.mcp_server.mail_http import build_mail_http_app
from examples.mcp_server.mail_identity import mail_actor_for_request
from examples.mcp_server.mail_runtime import MailRuntimeUnavailable, mail_runtime
from examples.mcp_server.mail_tools import MAIL_TOOLS, register_mail_tools
from examples.mcp_server.oauth_provider import GatewayOAuthProvider, hash_token
from examples.mcp_server.token_store import StoredTokenEntry, TokenStore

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
    reply_request = request("accepted-reply", recipient=A.project, reply_to=first.id)
    reply = await store.send(B, reply_request)
    assert await store.send(B, reply_request) == reply
    async with mail_db.begin() as session:
        grant = await session.get(MailboxGrant, (B.project, B.principal))
        grant.can_read = False
    with pytest.raises(MailDenied):
        await store.inbox(B)
    with pytest.raises(MailDenied):
        await store.send(B, request("read-oracle", recipient=A.project, reply_to=first.id))
    with pytest.raises(MailDenied):
        await store.send(B, reply_request)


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
async def test_unread_summary_is_scoped_bounded_and_non_mutating(mail_db):
    store = MailStore(mail_db)
    zero = await store.unread_summary(B)
    assert zero.model_dump() == {
        "project": B.project, "unread": 0, "senders": (), "senders_truncated": False
    }
    first = await store.send(A, request("first", body="Private content"))
    await store.send(A, request("second"))
    other = await store.send(C, request("third"))
    await store.send(B, request("outgoing", recipient=A.project))
    summary = await store.unread_summary(B, sender_limit=1)
    assert summary.unread == 3
    assert summary.senders == (A.project,)
    assert summary.senders_truncated is True
    assert "Private content" not in summary.model_dump_json()
    assert first.id not in summary.model_dump_json()
    assert (await store.open_message(B, first.id)).read_at is None
    assert (await store.open_message(A, first.id)) == first
    with pytest.raises(MailDenied, match="Message unavailable"):
        await store.open_message(C, first.id)
    with pytest.raises(MailDenied, match="Message unavailable"):
        await store.open_message(C, uuid4().hex)
    assert (await store.unread_summary(B)).unread == 3
    await store.acknowledge(B, first.id, read_only=True)
    summary = await store.unread_summary(B)
    assert summary.unread == 2
    assert summary.senders == (A.project, C.project)
    assert not summary.senders_truncated
    await store.acknowledge(B, other.id)
    assert (await store.unread_summary(B)).unread == 1
    forged = MailActor(principal=C.principal, project=B.project)
    with pytest.raises(MailDenied):
        await store.unread_summary(forged)
    with pytest.raises(MailDenied):
        await store.open_message(forged, first.id)
    async with mail_db.begin() as session:
        grant = await session.get(MailboxGrant, (B.project, B.principal))
        grant.can_read = False
    with pytest.raises(MailDenied):
        await store.unread_summary(B)
    with pytest.raises(MailDenied):
        await store.open_message(B, first.id)


@pytest.mark.parametrize("limit", [0, 11, -1, True, 1.5])
@pytest.mark.asyncio
async def test_summary_rejects_invalid_limit_before_db(limit):
    store = MailStore(None)
    with pytest.raises(ValueError, match="Invalid mail sender limit"):
        await store.unread_summary(B, sender_limit=limit)


@pytest.mark.asyncio
async def test_authenticated_project_mail_round_trip(mail_db, tmp_path):
    """Actual provider + SDK request context + durable PG grant on each call."""
    token_store = TokenStore(str(tmp_path / "mail_tokens.json"))
    token_store.prepare_durable_storage()
    credentials = {
        project: "mcp-mail-v1_synthetic-mail-" + uuid4().hex for project in (A.project, B.project)
    }
    for project, credential in credentials.items():
        token_store.add(StoredTokenEntry(
            id=uuid4().hex,
            token_hash=hash_token(credential),
            name=project,
            profile="mail-agent",
            scopes=["mcp:mail:read", "mcp:mail:send"],
            created_at=datetime.now(UTC).isoformat(),
        ))
    provider = GatewayOAuthProvider()
    provider.set_token_store(token_store)
    assert provider.load_tokens() == 2

    async def resolve(project, credential_project, scope):
        token = await provider.load_access_token(credentials[credential_project])
        assert token is not None
        reset = auth_context_var.set(AuthenticatedUser(auth_info=token))
        try:
            return await mail_actor_for_request(project, scope=scope, token_store=token_store)
        finally:
            auth_context_var.reset(reset)

    # This fixture is the explicit provisioning authority, not the client.
    # Merely naming a project is insufficient to obtain its grant.
    actors = {
        project: await resolve(project, project, "mcp:mail:read") for project in credentials
    }
    async with mail_db.begin() as session:
        for actor in actors.values():
            session.add(MailboxGrant(project=actor.project, principal=actor.principal,
                                     can_read=True, can_send=True))
    store = MailStore(mail_db)
    forged = await resolve(B.project, A.project, "mcp:mail:read")
    with pytest.raises(MailDenied):
        await store.unread_summary(forged)
    forged_send = await resolve(B.project, A.project, "mcp:mail:send")
    with pytest.raises(MailDenied):
        await store.send(forged_send, request("forged", recipient=A.project))

    first = await store.send(await resolve(A.project, A.project, "mcp:mail:send"),
                             request("authenticated-request"))
    reopened = MailStore(mail_db)
    recipient = await resolve(B.project, B.project, "mcp:mail:read")
    assert (await reopened.unread_summary(recipient)).unread == 1
    assert (await reopened.open_message(recipient, first.id)) == first
    assert (await reopened.acknowledge(recipient, first.id)).ack_at is not None
    assert (await reopened.unread_summary(recipient)).unread == 0
    reply = await reopened.send(
        await resolve(B.project, B.project, "mcp:mail:send"),
        request("authenticated-reply", recipient=A.project, reply_to=first.id, body="Done"),
    )
    assert reply.thread_id == first.thread_id
    assert await reopened.inbox(await resolve(A.project, A.project, "mcp:mail:read")) == [reply]

    # Exercise actual MCP tool registration and dispatch, not only store calls.
    # No listener is started and no production toolset is modified.
    mcp = FastMCP("mail-contract-test")
    await register_mail_tools(mcp, reopened, token_store)
    assert {tool.name for tool in await mcp.list_tools()} == MAIL_TOOLS

    async def invoke(project, credential_project, tool, **fields):
        access = await provider.load_access_token(credentials[credential_project])
        assert access is not None
        reset = auth_context_var.set(AuthenticatedUser(auth_info=access))
        try:
            result = await mcp.call_tool(tool, {"request": {"project": project, **fields}})
            assert result.structuredContent is not None
            return result
        finally:
            auth_context_var.reset(reset)

    message = request("mcp-request", body="MCP private text").model_dump()
    denied = await invoke(B.project, A.project, "mail_send", message=message)
    assert denied.isError
    sent = await invoke(A.project, A.project, "mail_send", message=message)
    assert not sent.isError
    mid = sent.structuredContent["result"]["id"]
    replay = await invoke(A.project, A.project, "mail_send", message=message)
    assert replay.structuredContent["result"]["id"] == mid
    assert "body" not in sent.structuredContent["result"]
    page = await invoke(B.project, B.project, "mail_inbox", after_sequence=first.sequence)
    assert page.structuredContent["result"]["messages"][0]["id"] == mid
    assert "body" not in page.structuredContent["result"]["messages"][0]
    summary = await invoke(B.project, B.project, "mail_summary")
    assert summary.structuredContent["result"]["unread"] == 1
    opened = await invoke(B.project, B.project, "mail_open", message_id=mid)
    assert opened.structuredContent["result"]["body"] == "MCP private text"
    assert opened.structuredContent["result"]["read_at"] is None
    ack = await invoke(B.project, B.project, "mail_ack", message_id=mid)
    assert ack.structuredContent["result"]["ack_at"] is not None
    reply_message = request(
        "mcp-reply", recipient=A.project, reply_to=mid, body="MCP reply",
    ).model_dump()
    sent_reply = await invoke(B.project, B.project, "mail_reply", message=reply_message)
    assert not sent_reply.isError
    assert sent_reply.structuredContent["result"]["thread_id"] == mid

    # Transport qualification: real HTTP JSON-RPC through SDK middleware,
    # no injected auth context, existing DB store and exact fixture grants.
    app = await build_mail_http_app(
        reopened, provider, token_store,
        issuer_url="https://mail.example.test",
        resource_url="https://mail.example.test/mcp",
        allowed_hosts=("mail.example.test",),
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://mail.example.test",
        ) as client:
            async def call_http(project, credential_project, name, **fields):
                return await client.post("/mcp", headers={
                    "Authorization": "Bearer " + credentials[credential_project],
                    "Accept": "application/json, text/event-stream",
                    "MCP-Protocol-Version": "2025-06-18",
                }, json={
                    "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": name, "arguments": {
                        "request": {"project": project, **fields},
                    }},
                })

            async def success(project, credential_project, name, **fields):
                response = await call_http(project, credential_project, name, **fields)
                assert response.status_code == 200
                payload = response.json()["result"]
                assert not payload["isError"]
                return payload["structuredContent"]["result"]

            outgoing = request("http-request", body="HTTP private text").model_dump()
            denied = await call_http(B.project, A.project, "mail_send", message=outgoing)
            assert denied.json()["result"]["isError"]
            sent_http = await success(A.project, A.project, "mail_send", message=outgoing)
            http_id = sent_http["id"]
            assert (await success(A.project, A.project, "mail_send", message=outgoing))["id"] == http_id
            assert (await success(B.project, B.project, "mail_summary"))["unread"] == 1
            received_http = await success(
                B.project, B.project, "mail_inbox", after_sequence=sent_http["sequence"] - 1,
            )
            assert received_http["messages"][0]["id"] == http_id
            assert "body" not in received_http["messages"][0]
            assert (await success(
                B.project, B.project, "mail_open", message_id=http_id,
            ))["body"] == "HTTP private text"
            assert (await success(
                B.project, B.project, "mail_ack", message_id=http_id,
            ))["ack_at"] is not None
            http_reply = request(
                "http-reply", recipient=A.project, reply_to=http_id, body="HTTP reply",
            ).model_dump()
            assert (await success(
                B.project, B.project, "mail_reply", message=http_reply,
            ))["thread_id"] == http_id
            # Revoke while the provider still recognizes its cached bearer.
            entry = token_store.find_by_hash(hash_token(credentials[B.project]))
            assert entry is not None and token_store.revoke(entry.id) is not None
            assert (await call_http(B.project, B.project, "mail_summary")).status_code == 401

    with pytest.raises(MailDenied):
        await resolve(B.project, B.project, "mcp:mail:read")
    denied = await invoke(B.project, B.project, "mail_summary")
    assert denied.isError and denied.structuredContent["error"]["code"] == "POLICY_DENIED"


@pytest.mark.asyncio
@pytest.mark.parametrize("writer,reader", [
    ("", "postgresql://reader:secret@localhost/db"),
    ("postgresql://writer:secret@localhost/db", ""),
    ("postgresql://writer:secret@localhost/db", "postgresql://writer:other@localhost/db"),
    ("postgresql://writer:secret@localhost/db", "postgresql://reader:secret@other/db"),
    ("postgresql://writer:secret@localhost/db", "postgresql://reader:secret@localhost/other"),
    ("postgresql://writer:secret@localhost/db?host=other", "postgresql://reader:secret@localhost/db"),
])
async def test_mail_runtime_requires_explicit_distinct_db_configuration(writer, reader):
    with pytest.raises(MailRuntimeUnavailable, match="Invalid mail database configuration") as exc:
        async with mail_runtime(
            writer, reader, None, None, issuer_url="https://mail.example.test",
            resource_url="https://mail.example.test/agent-mail/mcp",
            allowed_hosts=("mail.example.test",),
        ):
            pytest.fail("Unsafe runtime started")
    assert "secret" not in str(exc.value)


@pytest.mark.asyncio
async def test_mail_runtime_actual_roles_and_pool_lifecycle(mail_db, tmp_path):
    raw = make_url(os.environ["FLEET_TEST_PG_DSN"]).set(drivername="postgresql")
    assert raw.database == "fleet_test"
    admin_dsn = raw.render_as_string(hide_password=False)
    writer, reader = ("mail_runtime_" + uuid4().hex for _ in range(2))
    password = uuid4().hex
    writer_dsn = raw.set(username=writer, password=password).render_as_string(hide_password=False)
    reader_dsn = raw.set(username=reader, password=password).render_as_string(hide_password=False)
    async with mail_db() as session:
        schema = (await session.execute(text("SELECT current_schema()"))).scalar_one()
    assert schema.startswith("mail_test_")
    tokens = TokenStore(str(tmp_path / "runtime-tokens.json"))
    tokens.prepare_durable_storage()
    token = "mcp-mail-v1_synthetic-runtime-" + uuid4().hex
    tokens.add(StoredTokenEntry(
        id=uuid4().hex, token_hash=hash_token(token), name="fixture",
        profile="mail-agent", scopes=["mcp:mail:read", "mcp:mail:send"],
        created_at=datetime.now(UTC).isoformat(),
    ))
    provider = GatewayOAuthProvider()
    provider.set_token_store(tokens)
    assert provider.load_tokens() == 1
    access = await provider.load_access_token(token)
    assert access is not None
    reset = auth_context_var.set(AuthenticatedUser(auth_info=access))
    try:
        actor = await mail_actor_for_request(A.project, scope="mcp:mail:send", token_store=tokens)
    finally:
        auth_context_var.reset(reset)
    async with mail_db.begin() as session:
        session.add(MailboxGrant(project=actor.project, principal=actor.principal,
                                 can_read=True, can_send=True))
    admin = await asyncpg.connect(admin_dsn)
    created = False

    async def assert_closed(role):
        # Backend exit can lag behind the client transport close briefly.
        for _ in range(40):
            if await admin.fetchval("SELECT count(*) FROM pg_stat_activity WHERE usename=$1", role) == 0:
                return
            await asyncio.sleep(0.05)
        pytest.fail("Runtime database connection survived shutdown")

    def runtime(w=writer_dsn, r=reader_dsn):
        return mail_runtime(
            w, r, provider, tokens, issuer_url="https://mail.example.test",
            resource_url="https://mail.example.test/agent-mail/mcp",
            allowed_hosts=("mail.example.test",), schema=schema,
        )

    try:
        async with admin.transaction():
            for role in (writer, reader):
                await admin.execute(f"CREATE ROLE {role} LOGIN PASSWORD '{password}'")
                await admin.execute(f'GRANT USAGE ON SCHEMA "{schema}" TO {role}')
            await admin.execute(f'GRANT SELECT ON ALL TABLES IN SCHEMA "{schema}" TO {writer}')
            await admin.execute(f'GRANT UPDATE(last_sequence) ON "{schema}".agent_mailboxes TO {writer}')
            await admin.execute(f'GRANT UPDATE(can_read) ON "{schema}".agent_mailbox_grants TO {writer}')
            await admin.execute(f'GRANT INSERT, UPDATE(read_at,ack_at) ON "{schema}".agent_mail_messages TO {writer}')
        created = True
        with pytest.raises(MailRuntimeUnavailable):
            async with runtime(r=admin_dsn):
                pytest.fail("Privileged reader accepted")
        with pytest.raises(MailRuntimeUnavailable):
            async with runtime(w=admin_dsn):
                pytest.fail("Privileged writer accepted")
        async with runtime() as app:
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="https://mail.example.test",
                ) as client:
                    response = await client.post("/mcp", headers={
                        "Authorization": "Bearer " + token,
                        "Accept": "application/json, text/event-stream",
                        "MCP-Protocol-Version": "2025-06-18",
                    }, json={
                        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                        "params": {"name": "mail_send", "arguments": {"request": {
                            "project": A.project, "message": request("runtime-send").model_dump(),
                        }}},
                    })
                    assert response.status_code == 200
                    result = response.json()["result"]
                    assert not result["isError"], result
                    assert (await MailStore(mail_db).inbox(B))[0].id == result["structuredContent"]["result"]["id"]
            count = await admin.fetchval("SELECT count(*) FROM pg_stat_activity WHERE usename=$1", writer)
            assert 1 <= count <= 2
        await assert_closed(writer)
        await assert_closed(reader)

        await admin.execute(f'GRANT SELECT(body) ON "{schema}".agent_mail_messages TO {reader}')
        with pytest.raises(MailRuntimeUnavailable):
            async with runtime():
                pytest.fail("Unsafe reader ACL accepted")
        await admin.execute(f'REVOKE SELECT(body) ON "{schema}".agent_mail_messages FROM {reader}')
        await admin.execute(f'REVOKE INSERT ON "{schema}".agent_mail_messages FROM {writer}')
        with pytest.raises(MailRuntimeUnavailable):
            async with runtime():
                pytest.fail("Incomplete writer ACL accepted")
        await assert_closed(writer)
        await assert_closed(reader)
    finally:
        try:
            if created:
                async with admin.transaction():
                    for role in (writer, reader):
                        await admin.execute(f"DROP OWNED BY {role}")
                        await admin.execute(f"DROP ROLE {role}")
        finally:
            await admin.close()


@pytest.mark.asyncio
async def test_role_acl_observation_failure_is_sanitized():
    from unittest.mock import AsyncMock

    from scripts.prepare_agent_mail_roles import (
        READER,
        RolePreparationError,
        _verify_acl,
    )

    conn = AsyncMock(spec=asyncpg.Connection)
    conn.fetch.side_effect = asyncpg.UndefinedFunctionError("sensitive connection diagnostics")
    with pytest.raises(RolePreparationError, match=r"stage=table_acl sqlstate=42883") as exc:
        await _verify_acl(conn, READER, "public")
    assert "sensitive" not in str(exc.value)
    conn.fetchval.assert_not_awaited()


@pytest.mark.asyncio
async def test_operator_role_preparation_exact_acl_and_atomic_refusal(mail_db):
    from scripts.prepare_agent_mail_roles import (
        READER,
        WRITER,
        RolePreparationError,
        prepare_roles,
    )

    raw = make_url(os.environ["FLEET_TEST_PG_DSN"]).set(drivername="postgresql")
    assert raw.database == "fleet_test"
    async with mail_db() as session:
        schema = (await session.execute(text("SELECT current_schema()"))).scalar_one()
    assert schema.startswith("mail_test_")
    admin = await asyncpg.connect(raw.render_as_string(hide_password=False))
    created = False

    async def role_count():
        return await admin.fetchval(
            "SELECT count(*) FROM pg_catalog.pg_roles WHERE rolname=ANY($1::name[])",
            [READER, WRITER],
        )

    try:
        # Never adopt or clean up pre-existing names in even the disposable DB.
        assert await role_count() == 0
        await admin.execute(f'CREATE TABLE "{schema}".alembic_version (version_num text)')
        await admin.execute(f'CREATE TABLE "{schema}".fleet_worker_pool (pool text, capacity integer)')
        await admin.execute(f'CREATE TABLE "{schema}".private_probe (payload text, discarded text)')
        await admin.execute(f'ALTER TABLE "{schema}".private_probe DROP COLUMN discarded')
        await admin.execute(f'CREATE INDEX ON "{schema}".private_probe(payload)')
        await admin.execute(f'CREATE SEQUENCE "{schema}".private_sequence')
        await admin.execute(f"""INSERT INTO "{schema}".alembic_version VALUES ('007_agent_mail')""")
        await admin.execute(f"""INSERT INTO "{schema}".fleet_worker_pool VALUES ('fixture', 2)""")
        with pytest.raises(RolePreparationError, match="Mail data already exists"):
            await prepare_roles(admin, schema=schema)
        assert await role_count() == 0

        # Remove only this test's synthetic fixture rows.
        async with admin.transaction():
            await admin.execute(f'DELETE FROM "{schema}".agent_mailbox_grants')
            await admin.execute(f'DELETE FROM "{schema}".agent_mailboxes')
        await admin.execute(f'GRANT SELECT(payload) ON "{schema}".private_probe TO PUBLIC')
        with pytest.raises(RolePreparationError, match="Unexpected effective column privilege"):
            await prepare_roles(admin, schema=schema)
        # Both role creations and their grants must roll back together.
        assert await role_count() == 0
        await admin.execute(f'REVOKE SELECT(payload) ON "{schema}".private_probe FROM PUBLIC')
        await prepare_roles(admin, schema=schema)
        created = True
        assert await role_count() == 2
        roles = await admin.fetch(
            """SELECT rolcanlogin, rolsuper, rolcreatedb, rolcreaterole, rolinherit,
                      rolreplication, rolbypassrls FROM pg_catalog.pg_roles
               WHERE rolname=ANY($1::name[])""", [READER, WRITER],
        )
        assert len(roles) == 2 and all(not any(row.values()) for row in roles)
        async with admin.transaction():
            await admin.execute(f"SET LOCAL ROLE {READER}")
            assert await admin.fetchval(f'SELECT version_num FROM "{schema}".alembic_version') == "007_agent_mail"
            assert await admin.fetchval(f'SELECT capacity FROM "{schema}".fleet_worker_pool') == 2
            for table in ("agent_mail_messages", "agent_mailbox_grants", "private_probe"):
                with pytest.raises(asyncpg.InsufficientPrivilegeError):
                    async with admin.transaction():
                        await admin.fetch(f'SELECT * FROM "{schema}".{table}')
        async with admin.transaction():
            await admin.execute(f"SET LOCAL ROLE {WRITER}")
            assert await admin.fetchval(f'SELECT count(*) FROM "{schema}".agent_mail_messages') == 0
            for statement in (
                f'SELECT * FROM "{schema}".fleet_worker_pool',
                f'UPDATE "{schema}".agent_mail_messages SET body=\'forbidden\'',
                f'DELETE FROM "{schema}".agent_mail_messages',
                f'INSERT INTO "{schema}".agent_mailbox_grants(project,principal) VALUES (\'x\',\'y\')',
            ):
                with pytest.raises(asyncpg.InsufficientPrivilegeError):
                    async with admin.transaction():
                        await admin.execute(statement)
        with pytest.raises(RolePreparationError, match="Role already exists"):
            await prepare_roles(admin, schema=schema)
        assert await role_count() == 2
    finally:
        try:
            if created:
                async with admin.transaction():
                    for role in (READER, WRITER):
                        await admin.execute(f"DROP OWNED BY {role}")
                        await admin.execute(f"DROP ROLE {role}")
        finally:
            await admin.close()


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
