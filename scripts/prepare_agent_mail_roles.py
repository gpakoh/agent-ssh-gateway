"""Operator-only preparation of the two Agent Mail SQL roles.

No runtime registration, password generation, credential publication or
LOGIN activation. Run only through the approved database administration
channel. Existing roles are never adopted or modified by this operation.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re

import asyncpg

READER = "gateway_query_reader_v1"
WRITER = "gateway_mail_writer_v1"
READ_TABLES = frozenset({"alembic_version", "fleet_worker_pool"})
MAIL_TABLES = frozenset({"agent_mailboxes", "agent_mailbox_grants", "agent_mail_messages"})
UPDATE_COLUMNS = {
    "agent_mailboxes": {"last_sequence"},
    "agent_mailbox_grants": {"can_read"},
    "agent_mail_messages": {"read_at", "ack_at"},
}


class RolePreparationError(RuntimeError):
    """Sanitized operator failure, never including database credentials."""


# PostgreSQL may reorder WHERE predicates. Materialize the eligible
# relation/attribute sets before calling object-kind-specific ACL functions.
_TABLE_ACL = """
WITH relations AS MATERIALIZED (
    SELECT n.nspname AS schema_name, c.relname AS relation_name, c.oid
    FROM pg_catalog.pg_class c
    JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
    WHERE c.relkind IN ('r','p','v','m','f')
      AND n.nspname NOT IN ('pg_catalog','information_schema')
      AND n.nspname NOT LIKE 'pg_toast%'
)
SELECT r.schema_name, r.relation_name, p.privilege
FROM relations r
CROSS JOIN pg_catalog.unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE','TRUNCATE','REFERENCES','TRIGGER']) p(privilege)
WHERE pg_catalog.has_table_privilege($1::name,r.oid,p.privilege)
"""

_COLUMN_ACL = """
WITH columns AS MATERIALIZED (
    SELECT n.nspname AS schema_name, c.relname AS relation_name,
           c.oid, a.attname AS column_name, a.attnum
    FROM pg_catalog.pg_class c
    JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
    JOIN pg_catalog.pg_attribute a ON a.attrelid=c.oid
    WHERE c.relkind IN ('r','p','v','m','f')
      AND n.nspname NOT IN ('pg_catalog','information_schema')
      AND n.nspname NOT LIKE 'pg_toast%'
      AND a.attnum>0 AND NOT a.attisdropped
)
SELECT c.schema_name, c.relation_name, c.column_name, p.privilege
FROM columns c
CROSS JOIN pg_catalog.unnest(ARRAY['SELECT','INSERT','UPDATE','REFERENCES']) p(privilege)
WHERE pg_catalog.has_column_privilege($1::name,c.oid,c.attnum,p.privilege)
"""

_OTHER_ACL = """
SELECT
    EXISTS (SELECT 1 FROM pg_catalog.pg_namespace n
            WHERE n.nspname NOT LIKE 'pg_temp_%'
              AND pg_catalog.has_schema_privilege($1::name,n.oid,'CREATE'))
 OR EXISTS (SELECT 1 FROM pg_catalog.pg_class c
            WHERE CASE WHEN c.relkind='S' THEN
              pg_catalog.has_sequence_privilege($1::name,c.oid,'USAGE,SELECT,UPDATE')
              ELSE false END)
 OR EXISTS (SELECT 1 FROM pg_catalog.pg_proc p
            JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
            WHERE p.prosecdef AND n.nspname NOT IN ('pg_catalog','information_schema')
              AND pg_catalog.has_schema_privilege($1::name,n.oid,'USAGE')
              AND pg_catalog.has_function_privilege($1::name,p.oid,'EXECUTE'))
"""


def _sqlstate(exc: Exception) -> str:
    value = getattr(exc, "sqlstate", None)
    return value if isinstance(value, str) and re.fullmatch(r"[0-9A-Z]{5}", value) else "unknown"


async def _verify_acl(conn: asyncpg.Connection, role: str, schema: str) -> None:
    tables = READ_TABLES if role == READER else MAIL_TABLES
    expected = {(schema, table, "SELECT") for table in tables}
    if role == WRITER:
        expected.add((schema, "agent_mail_messages", "INSERT"))
    stage = "table_acl"
    try:
        rows = await conn.fetch(_TABLE_ACL, role)
        actual = {(r["schema_name"], r["relation_name"], r["privilege"]) for r in rows}
        if actual != expected:
            raise RolePreparationError("Unexpected effective table privileges")
        stage = "auxiliary_acl"
        if await conn.fetchval(_OTHER_ACL, role):
            raise RolePreparationError("Unexpected effective auxiliary privileges")
        stage = "column_acl"
        columns = await conn.fetch(_COLUMN_ACL, role)
    except RolePreparationError:
        raise
    except Exception as exc:
        raise RolePreparationError(
            f"Role ACL observation failed: stage={stage} sqlstate={_sqlstate(exc)}"
        ) from None
    updates = set()
    for row in columns:
        identity = (row["schema_name"], row["relation_name"], row["privilege"])
        if identity in expected:
            continue
        if (
            role == WRITER and row["schema_name"] == schema
            and row["privilege"] == "UPDATE"
            and row["column_name"] in UPDATE_COLUMNS.get(row["relation_name"], set())
        ):
            updates.add((row["relation_name"], row["column_name"]))
            continue
        raise RolePreparationError("Unexpected effective column privilege")
    required = {(table, col) for table, cols in UPDATE_COLUMNS.items() for col in cols}
    if updates != (required if role == WRITER else set()):
        raise RolePreparationError("Missing required writer column privileges")


async def prepare_roles(conn: asyncpg.Connection, *, schema: str = "public") -> None:
    """Atomically create fresh NOLOGIN roles and verify effective ACLs.

    The only alternate database/schema is the disposable Fleet CI fixture.
    No automatic adoption, rotation, PUBLIC revocation or unrelated DDL.
    """
    stage = "database"
    try:
        db = await conn.fetchval("SELECT current_database()")
        if not (
            (db == "gateway" and schema == "public")
            or (db == "fleet_test" and re.fullmatch(r"mail_test_[0-9a-f]{32}", schema))
        ):
            raise RolePreparationError("Unexpected database or schema")
        stage = "transaction"
        async with conn.transaction():
            await conn.execute("SET LOCAL lock_timeout='5s'")
            await conn.execute("SET LOCAL statement_timeout='15s'")
            await conn.execute("SELECT pg_catalog.pg_advisory_xact_lock(1202, 1)")
            stage = "role_names"
            if await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM pg_catalog.pg_roles WHERE rolname=ANY($1::name[]))",
                [READER, WRITER],
            ):
                raise RolePreparationError("Role already exists; reconcile without replay")
            stage = "required_tables"
            rows = await conn.fetch(
                """SELECT c.relname FROM pg_catalog.pg_class c
                JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
                WHERE n.nspname=$1 AND c.relkind='r' AND c.relname=ANY($2::name[])""",
                schema, sorted(READ_TABLES | MAIL_TABLES),
            )
            if {r["relname"] for r in rows} != READ_TABLES | MAIL_TABLES:
                raise RolePreparationError("Required base tables missing")
            # Refuse initial preparation after private mail provisioning.
            # Lock only the mail tables; no lock on unrelated diagnostic rows.
            stage = "empty_mail"
            relations = ", ".join(f'"{schema}".{name}' for name in sorted(MAIL_TABLES))
            await conn.execute(f"LOCK TABLE {relations} IN SHARE ROW EXCLUSIVE MODE")
            for table in sorted(MAIL_TABLES):
                if await conn.fetchval(f'SELECT EXISTS(SELECT 1 FROM "{schema}".{table})'):
                    raise RolePreparationError("Mail data already exists")
            stage = "role_creation"
            for role in (READER, WRITER):
                await conn.execute(
                    f"CREATE ROLE {role} NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                    "NOINHERIT NOREPLICATION NOBYPASSRLS"
                )
                await conn.execute(f'GRANT USAGE ON SCHEMA "{schema}" TO {role}')
            stage = "grants"
            for table in sorted(READ_TABLES):
                await conn.execute(f'GRANT SELECT ON "{schema}".{table} TO {READER}')
            for table in sorted(MAIL_TABLES):
                await conn.execute(f'GRANT SELECT ON "{schema}".{table} TO {WRITER}')
            await conn.execute(f'GRANT INSERT ON "{schema}".agent_mail_messages TO {WRITER}')
            for table, columns in sorted(UPDATE_COLUMNS.items()):
                cols = ",".join(sorted(columns))
                await conn.execute(f'GRANT UPDATE({cols}) ON "{schema}".{table} TO {WRITER}')
            stage = "verification"
            for role in (READER, WRITER):
                await _verify_acl(conn, role, schema)
                # NOLOGIN is a mandatory postcondition, not a password setup.
                if await conn.fetchval(
                    "SELECT rolcanlogin FROM pg_catalog.pg_roles WHERE rolname=$1", role,
                ) is not False:
                    raise RolePreparationError("Prepared role unexpectedly allows login")
    except RolePreparationError:
        raise
    except Exception as exc:
        raise RolePreparationError(
            f"Role preparation failed: stage={stage} sqlstate={_sqlstate(exc)}; reconcile exact state"
        ) from None


async def _main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prepare", action="store_true", required=True)
    parser.parse_args()
    # Dedicated operator-provided environment only. Never accept a DSN in
    # argv, reuse a service DSN, print a secret, or modify docker/.env.
    dsn = os.environ.get("MCP_MAIL_PROVISION_ADMIN_DSN")
    if not dsn:
        print("MAIL_ROLE_PREPARATION_REFUSED missing operator connection")
        return 1
    try:
        conn = await asyncpg.connect(dsn, timeout=5, command_timeout=20)
        try:
            if await conn.fetchval("SELECT current_database()") != "gateway":
                raise RolePreparationError("Unexpected production database")
            await prepare_roles(conn)
        finally:
            await conn.close(timeout=5)
    except Exception:
        print("MAIL_ROLE_PREPARATION_REFUSED reconcile database state")
        return 1
    print("MAIL_ROLE_PREPARATION_PASS roles=2 login_enabled=0")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main()))
