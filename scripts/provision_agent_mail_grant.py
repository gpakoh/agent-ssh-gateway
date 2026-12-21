"""Operator-only provisioning of one explicit Agent Mail mailbox grant.

This closes the last code-level gap between the durable mail store and a
pilot: the store, HTTP transport and token issuance all exist, but grants
were previously created only by direct SQL/ORM in tests. There is no
runtime or MCP path to grant access, and there must not be one: a caller
must never grant itself a mailbox.

Run only through the approved database administration channel with a
dedicated locally supplied MCP_MAIL_PROVISION_ADMIN_DSN. Never accept a
DSN in argv, reuse a service DSN, print a secret, or modify docker/.env.
Provisioning creates the mailbox when absent and inserts the grant when
absent; an identical grant is a deterministic no-op, while a grant with
different capabilities is refused without any mutation. Mailbox grants
do not create credentials, enable the mail route, or grant SQL access.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re

import asyncpg

_PROJECT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")
_PRINCIPAL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_REQUIRED_TABLES = frozenset({"agent_mailboxes", "agent_mailbox_grants"})


class GrantProvisioningError(RuntimeError):
    """Sanitized operator failure, never including database credentials."""


def _sqlstate(exc: Exception) -> str:
    value = getattr(exc, "sqlstate", None)
    return value if isinstance(value, str) and re.fullmatch(r"[0-9A-Z]{5}", value) else "unknown"


async def provision_grant(
    conn: asyncpg.Connection,
    *,
    schema: str = "public",
    project: str,
    principal: str,
    can_read: bool,
    can_send: bool,
) -> bool:
    """Provision one mailbox grant atomically. Return True if inserted.

    The only alternate database/schema is the disposable Fleet CI fixture.
    No adoption, capability widening, revocation or unrelated DDL.
    """
    if not _PROJECT.fullmatch(project) or not _PRINCIPAL.fullmatch(principal):
        raise GrantProvisioningError("Invalid project or principal")
    if type(can_read) is not bool or type(can_send) is not bool or not (can_read or can_send):
        raise GrantProvisioningError("At least one mailbox capability is required")
    stage = "database"
    try:
        db = await conn.fetchval("SELECT current_database()")
        if not (
            (db == "gateway" and schema == "public")
            or (db == "fleet_test" and re.fullmatch(r"mail_test_[0-9a-f]{32}", schema))
        ):
            raise GrantProvisioningError("Unexpected database or schema")
        stage = "transaction"
        async with conn.transaction():
            await conn.execute("SET LOCAL lock_timeout='5s'")
            await conn.execute("SET LOCAL statement_timeout='15s'")
            await conn.execute("SELECT pg_catalog.pg_advisory_xact_lock(1202, 2)")
            stage = "required_tables"
            rows = await conn.fetch(
                """SELECT c.relname FROM pg_catalog.pg_class c
                JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
                WHERE n.nspname=$1 AND c.relkind='r' AND c.relname=ANY($2::name[])""",
                schema,
                sorted(_REQUIRED_TABLES),
            )
            if {r["relname"] for r in rows} != _REQUIRED_TABLES:
                raise GrantProvisioningError("Required mail tables missing")
            stage = "mailbox"
            await conn.execute(
                f'LOCK TABLE "{schema}".agent_mailboxes, "{schema}".agent_mailbox_grants '
                "IN SHARE ROW EXCLUSIVE MODE"
            )
            await conn.execute(
                f'INSERT INTO "{schema}".agent_mailboxes(project, last_sequence) '
                "VALUES ($1, 0) ON CONFLICT (project) DO NOTHING",
                project,
            )
            stage = "grant"
            existing = await conn.fetchrow(
                f'SELECT can_read, can_send FROM "{schema}".agent_mailbox_grants '
                "WHERE project=$1 AND principal=$2",
                project,
                principal,
            )
            if existing is not None:
                if existing["can_read"] != can_read or existing["can_send"] != can_send:
                    raise GrantProvisioningError(
                        "Grant already exists with different capabilities; reconcile without replay"
                    )
                return False
            await conn.execute(
                f'INSERT INTO "{schema}".agent_mailbox_grants(project, principal, can_read, can_send) '
                "VALUES ($1, $2, $3, $4)",
                project,
                principal,
                can_read,
                can_send,
            )
            return True
    except GrantProvisioningError:
        raise
    except Exception as exc:
        raise GrantProvisioningError(
            f"Grant provisioning failed: stage={stage} sqlstate={_sqlstate(exc)}; "
            "reconcile exact state"
        ) from None


async def _main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provision", action="store_true", required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--principal", required=True)
    parser.add_argument("--can-read", action="store_true")
    parser.add_argument("--can-send", action="store_true")
    args = parser.parse_args()
    # Dedicated operator-provided environment only. Never accept a DSN in
    # argv, reuse a service DSN, print a secret, or modify docker/.env.
    dsn = os.environ.get("MCP_MAIL_PROVISION_ADMIN_DSN")
    if not dsn:
        print("MAIL_GRANT_PROVISION_REFUSED missing operator connection")
        return 1
    try:
        conn = await asyncpg.connect(dsn, timeout=5, command_timeout=20)
        try:
            if await conn.fetchval("SELECT current_database()") != "gateway":
                raise GrantProvisioningError("Unexpected production database")
            inserted = await provision_grant(
                conn,
                project=args.project,
                principal=args.principal,
                can_read=args.can_read,
                can_send=args.can_send,
            )
        finally:
            await conn.close(timeout=5)
    except Exception:
        print("MAIL_GRANT_PROVISION_REFUSED reconcile database state")
        return 1
    print(
        f"MAIL_GRANT_PROVISION_PASS project={args.project} "
        f"can_read={str(args.can_read).lower()} can_send={str(args.can_send).lower()} "
        f"inserted={str(inserted).lower()}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main()))
