"""Bounded mail runtime resources, with observed SQL isolation prerequisites.

No automatic startup, role provisioning, or deployment attestation. The
caller must supply the actual configured generic query DSN and a dedicated
mail writer credential from the operator-controlled configuration.
"""

import re
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any
from urllib.parse import urlsplit

import asyncpg
from sqlalchemy import text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.applications import Starlette

from app.agent_mail import MailStore
from examples.mcp_client_remote.fleet.postgres_client import _check_query_identity
from examples.mcp_server.mail_http import MAIL_PATH, build_mail_http_app
from examples.mcp_server.oauth_provider import GatewayOAuthProvider
from examples.mcp_server.token_store import TokenStore


class MailRuntimeUnavailable(RuntimeError):
    """Sanitized failure to establish the required runtime resources."""


def _parse_dsn(value: str) -> URL:
    url = make_url(value)
    if (
        url.drivername not in ("postgres", "postgresql", "postgresql+asyncpg")
        or not url.host or not url.database or not url.username
        or not url.password or url.query
    ):
        raise ValueError("Incomplete or ambiguous mail database configuration")
    return url


def _validated_dsns(mail_dsn: str, query_dsn: str) -> tuple[URL, URL]:
    try:
        writer, reader = _parse_dsn(mail_dsn), _parse_dsn(query_dsn)
        if (
            (writer.host, writer.port or 5432, writer.database)
            != (reader.host, reader.port or 5432, reader.database)
            or writer.username == reader.username
        ):
            raise ValueError("Distinct logins on the same endpoint required")
        return writer, reader
    except Exception:
        raise MailRuntimeUnavailable("Invalid mail database configuration") from None


# Fixed catalog evidence, with schema bound as a value, never interpolated SQL.
# Compare actual connection/database/table observations, not just DSN strings.
_DATABASE_OBSERVATION = """
SELECT current_database() AS database_name,
       (SELECT oid FROM pg_catalog.pg_database WHERE datname=current_database()) AS database_oid,
       pg_catalog.inet_server_addr()::text AS server_addr,
       pg_catalog.inet_server_port() AS server_port,
       pg_catalog.to_regclass(pg_catalog.quote_ident({schema}) || '.agent_mailboxes')::oid AS boxes,
       pg_catalog.to_regclass(pg_catalog.quote_ident({schema}) || '.agent_mailbox_grants')::oid AS grants,
       pg_catalog.to_regclass(pg_catalog.quote_ident({schema}) || '.agent_mail_messages')::oid AS messages
"""

_WRITER_OBSERVATION = """
SELECT r.rolcanlogin AND NOT (
    r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication OR r.rolbypassrls
) AND current_user=session_user
AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_auth_members m WHERE m.member=r.oid)
AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_database d
                WHERE d.datname=current_database() AND d.datdba=r.oid)
AND NOT pg_catalog.has_schema_privilege(:schema, 'CREATE')
AND NOT EXISTS (
    SELECT 1 FROM pg_catalog.pg_class c
    JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
    WHERE n.nspname=:schema AND c.relname IN
    ('agent_mailboxes','agent_mailbox_grants','agent_mail_messages')
    AND c.relowner=r.oid
) AS restricted_writer,
pg_catalog.has_table_privilege(pg_catalog.quote_ident(:schema)||'.agent_mailboxes','SELECT')
AND pg_catalog.has_column_privilege(pg_catalog.quote_ident(:schema)||'.agent_mailboxes','last_sequence','UPDATE')
AND pg_catalog.has_table_privilege(pg_catalog.quote_ident(:schema)||'.agent_mailbox_grants','SELECT')
AND pg_catalog.has_any_column_privilege(pg_catalog.quote_ident(:schema)||'.agent_mailbox_grants','UPDATE')
AND pg_catalog.has_table_privilege(pg_catalog.quote_ident(:schema)||'.agent_mail_messages','SELECT')
AND pg_catalog.has_table_privilege(pg_catalog.quote_ident(:schema)||'.agent_mail_messages','INSERT')
AND pg_catalog.has_column_privilege(pg_catalog.quote_ident(:schema)||'.agent_mail_messages','read_at','UPDATE')
AND pg_catalog.has_column_privilege(pg_catalog.quote_ident(:schema)||'.agent_mail_messages','ack_at','UPDATE')
AS required_mail_acl
FROM pg_catalog.pg_roles r WHERE r.rolname=session_user
"""


def _observation(row: Any) -> tuple[Any, ...]:
    values = tuple(row[name] for name in (
        "database_name", "database_oid", "server_addr", "server_port",
        "boxes", "grants", "messages",
    ))
    if any(value is None for value in values):
        raise MailRuntimeUnavailable("Mail database identity unavailable")
    return values


def configured_mail_runtime(
    env: Mapping[str, str], *, auth_mode: str, public_url: str,
    query_dsn: str | None, provider: GatewayOAuthProvider | None,
) -> Callable[[], AbstractAsyncContextManager[Starlette]] | None:
    """Explicit process configuration; never allocate a pool at import time.

    The query DSN must be the one captured by the generic SQL adapter.
    Enabling this route is an operator decision after all-plane isolation
    and rollback qualification; this helper does not attest those gates.
    """
    enabled = env.get("MCP_AGENT_MAIL_ENABLED", "false").strip().lower()
    if enabled == "false":
        return None
    if enabled != "true":
        raise MailRuntimeUnavailable("Invalid mail enable setting")
    writer_dsn = env.get("MCP_AGENT_MAIL_DSN", "")
    token_store = provider._token_store if provider is not None else None
    if auth_mode != "oauth" or provider is None or token_store is None or not query_dsn:
        raise MailRuntimeUnavailable("Mail requires OAuth and isolated query configuration")
    _validated_dsns(writer_dsn, query_dsn)
    try:
        url = urlsplit(public_url)
        if (
            url.scheme != "https" or not url.hostname or url.username is not None
            or url.password is not None or url.path not in ("", "/")
            or url.query or url.fragment or "*" in url.netloc
        ):
            raise ValueError("Invalid public origin")
        # Accessing port validates its syntax/range.
        _ = url.port
        origin = "https://" + url.netloc
    except ValueError:
        raise MailRuntimeUnavailable("Mail requires an explicit HTTPS public origin") from None

    def factory() -> AbstractAsyncContextManager[Starlette]:
        return mail_runtime(
            writer_dsn, query_dsn, provider, token_store,
            issuer_url=origin, resource_url=origin + MAIL_PATH,
            allowed_hosts=(url.netloc,), allowed_origins=(),
        )

    return factory


@asynccontextmanager
async def mail_runtime(
    mail_dsn: str, query_dsn: str, provider: GatewayOAuthProvider, token_store: TokenStore,
    *, issuer_url: str, resource_url: str, allowed_hosts: tuple[str, ...],
    allowed_origins: tuple[str, ...] = (), schema: str = "public",
) -> AsyncIterator[Starlette]:
    """Own a bounded writer pool on the calling ASGI loop.

    Startup checks the actual reader and writer, closes the transient reader,
    and constructs the child. Caller owns the child SDK lifespan *inside*
    this context. No sessions are shared across event loops. No DDL or grants.
    This is point-in-time admission, not continuous all-plane attestation.
    """
    if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema):
        raise MailRuntimeUnavailable("Invalid mail schema")
    writer, reader = _validated_dsns(mail_dsn, query_dsn)
    engine = None
    try:
        try:
            # One short-lived reader connection; reuse the existing generic
            # identity guard instead of implementing another ACL policy.
            conn = await asyncpg.connect(
                dsn=reader.set(drivername="postgresql").render_as_string(hide_password=False),
                timeout=5, command_timeout=5,
                server_settings={"default_transaction_read_only": "on"},
            )
            try:
                await _check_query_identity(conn)
                observed = _observation(await conn.fetchrow(
                    _DATABASE_OBSERVATION.format(schema="$1"), schema,
                ))
            finally:
                await conn.close(timeout=5)
            engine = create_async_engine(
                writer.set(drivername="postgresql+asyncpg"),
                pool_size=2, max_overflow=0, pool_timeout=5,
                pool_pre_ping=True, hide_parameters=True,
                connect_args={"timeout": 5, "command_timeout": 15, "server_settings": {
                    "search_path": "pg_catalog," + schema,
                    "statement_timeout": "15000", "lock_timeout": "5000",
                }},
            )
            async with engine.connect() as connection:
                identity = (await connection.execute(text(
                    _DATABASE_OBSERVATION.format(schema=":schema"),
                ), {"schema": schema})).mappings().one()
                if _observation(identity) != observed:
                    raise MailRuntimeUnavailable("Mail database identity mismatch")
                access = (await connection.execute(
                    text(_WRITER_OBSERVATION), {"schema": schema},
                )).mappings().one()
                if not all(access[name] is True for name in ("restricted_writer", "required_mail_acl")):
                    raise MailRuntimeUnavailable("Mail writer failed ACL preflight")
            app = await build_mail_http_app(
                MailStore(async_sessionmaker(engine, expire_on_commit=False)), provider, token_store,
                issuer_url=issuer_url, resource_url=resource_url, allowed_hosts=allowed_hosts,
                allowed_origins=allowed_origins,
            )
        except Exception:
            raise MailRuntimeUnavailable("Mail runtime isolation preflight failed") from None
        yield app
    finally:
        if engine is not None:
            await engine.dispose()
