"""Read-only asyncpg wrapper for Postgres MCP adapter.

SQL guardrails:
- Multi-statement ban (0-1 trailing semicolon allowed)
- Only SELECT/WITH queries
- DDL/DML/DCL keyword block
- System schema reference block for user queries
- Dangerous function block
- SET/role switching block
- Max row limit enforced via subquery wrapping
"""

from __future__ import annotations

import asyncio
import re
from typing import Any
from urllib.parse import urlsplit

import asyncpg

QUERY_TIMEOUT = 30
MAX_RESULT_ROWS = 1000
MAX_SQL_LENGTH = 8192

SYSTEM_SCHEMA_RE = re.compile(
    r"\b(pg_catalog|information_schema|pg_toast)\b",
    re.IGNORECASE,
)

DDL_BLOCKLIST = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|TRUNCATE"
    r"|COPY|CALL|VACUUM|ANALYZE|GRANT|REVOKE|LISTEN|NOTIFY"
    r"|EXECUTE|IMPORT|EXPLAIN\s+ANALYZE"
    r"|pg_sleep|pg_terminate_backend|pg_cancel_backend"
    r"|lo_import|lo_export)\b",
    re.IGNORECASE,
)


def _mask_literals(sql: str) -> str:
    """Blank out string literals, quoted identifiers, comments and
    dollar-quoted bodies so the regex guards (and the semicolon count) only
    ever see real syntax.

    Without this, ';' or a DDL keyword inside a literal (SELECT ';',
    SELECT 'delete') trips the guards. Positions are preserved (each masked
    character becomes a space) so \b word boundaries keep working.
    """
    out = list(sql)
    n = len(sql)
    i = 0
    while i < n:
        c = sql[i]
        if c == "'":
            if i > 0 and sql[i - 1] in "eE" and _is_word_boundary(sql, i - 1):
                end = _find_escaped_quote(sql, i + 1, backslash=True)
            else:
                end = _find_escaped_quote(sql, i + 1, backslash=False)
            for k in range(i, min(end + 1, n)):
                out[k] = " "
            i = end + 1
        elif c == '"':
            end = _find_escaped_quote(sql, i + 1, backslash=False, doubled='"')
            for k in range(i, min(end + 1, n)):
                out[k] = " "
            i = end + 1
        elif c == "-" and i + 1 < n and sql[i + 1] == "-":
            end = n
            nl = sql.find("\n", i)
            if nl != -1:
                end = nl
            for k in range(i, end):
                out[k] = " "
            i = end
        elif c == "/" and i + 1 < n and sql[i + 1] == "*":
            end = sql.find("*/", i + 2)
            if end == -1:
                end = n
            else:
                end += 2
            for k in range(i, min(end, n)):
                out[k] = " "
            i = min(end, n)
        elif c == "$":
            tag = _match_dollar_tag(sql, i)
            if tag is not None:
                end = sql.find(tag, i + len(tag))
                if end != -1:
                    for k in range(i, end + len(tag)):
                        out[k] = " "
                    i = end + len(tag)
                    continue
            i += 1
        else:
            i += 1
    return "".join(out)


def _is_word_boundary(sql: str, idx: int) -> bool:
    return idx == 0 or not (sql[idx - 1].isalnum() or sql[idx - 1] == "_")


def _find_escaped_quote(sql: str, start: int, *, backslash: bool, doubled: str = "'") -> int:
    """Return the index of the closing quote that is not itself escaped."""
    n = len(sql)
    i = start
    while i < n:
        if sql[i] == doubled:
            if i + 1 < n and sql[i + 1] == doubled:
                i += 2
                continue
            return i
        if backslash and sql[i] == "\\":
            i += 2
            continue
        i += 1
    return n


def _match_dollar_tag(sql: str, i: int) -> str | None:
    """Match a dollar-quote tag at position i: $$, $tag$ with [A-Za-z_][A-Za-z0-9_]*."""
    if sql[i] != "$":
        return None
    j = i + 1
    if j < len(sql) and sql[j] == "$":
        return "$$"
    if j < len(sql) and (sql[j].isalpha() or sql[j] == "_"):
        j += 1
        while j < len(sql) and (sql[j].isalnum() or sql[j] == "_"):
            j += 1
        if j < len(sql) and sql[j] == "$":
            return sql[i : j + 1]
    return None


class QueryIsolationError(RuntimeError):
    """The configured query connection cannot establish the isolation guard."""


# Fixed catalog query, never derived from user SQL. PostgreSQL privileges,
# not the lexical SQL filter, enforce the direct access boundary.
_QUERY_IDENTITY_SQL = """
SELECT
    r.rolcanlogin AND NOT (
        r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication
        OR r.rolbypassrls
    ) AND current_user = session_user
    AND NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_auth_members m WHERE m.member = r.oid
    )
    AND NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_database d
        WHERE d.datname = current_database() AND d.datdba = r.oid
    ) AS restricted_login,
    NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_class c
        WHERE c.relname IN ('agent_mailboxes', 'agent_mailbox_grants', 'agent_mail_messages')
          AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
          AND (
            pg_catalog.has_table_privilege(c.oid, 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
            OR pg_catalog.has_any_column_privilege(c.oid, 'SELECT,INSERT,UPDATE,REFERENCES')
          )
    ) AS mail_acl_denied,
    NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_class c
        JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
        WHERE c.relkind IN ('v', 'm', 'f')
          AND n.nspname NOT IN ('pg_catalog', 'information_schema')
          AND (
            pg_catalog.has_table_privilege(c.oid, 'SELECT')
            OR pg_catalog.has_any_column_privilege(c.oid, 'SELECT')
          )
    ) AS no_readable_user_views,
    NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_proc p
        JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
        WHERE p.prosecdef AND n.nspname NOT IN ('pg_catalog', 'information_schema')
          AND pg_catalog.has_schema_privilege(n.oid, 'USAGE')
          AND pg_catalog.has_function_privilege(p.oid, 'EXECUTE')
    ) AS no_callable_user_definers
FROM pg_catalog.pg_roles r WHERE r.rolname = session_user
"""


async def _check_query_identity(conn: Any) -> None:
    try:
        row = await conn.fetchrow(_QUERY_IDENTITY_SQL)
        if row is not None and all(row[name] is True for name in (
            "restricted_login", "mail_acl_denied",
            "no_readable_user_views", "no_callable_user_definers",
        )):
            return
    except Exception:
        # Never echo server diagnostics or connection parameters here.
        pass
    raise QueryIsolationError("PostgreSQL query identity failed isolation preflight")


class PostgresClient:
    def __init__(self, dsn: str, *, require_isolated_role: bool = False) -> None:
        self._dsn = dsn
        self._require_isolated_role = require_isolated_role
        self._pool: asyncpg.Pool | None = None
        self._pool_lock = asyncio.Lock()

    async def _ensure_pool(self) -> asyncpg.Pool:
        async with self._pool_lock:
            if self._pool is None:
                options: dict[str, Any] = {}
                if self._require_isolated_role:
                    try:
                        parsed = urlsplit(self._dsn)
                        if (
                            parsed.scheme not in ("postgres", "postgresql")
                            or not parsed.hostname or not parsed.username
                            or not parsed.path.strip("/")
                        ):
                            raise ValueError("Incomplete query DSN")
                    except ValueError:
                        raise QueryIsolationError("Invalid isolated query DSN") from None
                    # Revalidate on every checkout, including reused pool
                    # connections. A rejected setup never runs caller SQL.
                    options["setup"] = _check_query_identity
                try:
                    self._pool = await asyncpg.create_pool(
                        dsn=self._dsn,
                        min_size=1,
                        max_size=5,
                        command_timeout=QUERY_TIMEOUT,
                        server_settings={
                            "default_transaction_read_only": "on",
                            "statement_timeout": f"{QUERY_TIMEOUT * 1000}",
                        },
                        **options,
                    )
                except Exception:
                    if self._require_isolated_role:
                        raise QueryIsolationError("Isolated PostgreSQL query connection unavailable") from None
                    raise
            return self._pool

    async def close(self) -> None:
        if self._pool:
            await self._pool.close()
            self._pool = None

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        sql_stripped = sql.strip()
        if len(sql_stripped) > MAX_SQL_LENGTH:
            raise ValueError(f"SQL exceeds max length ({len(sql_stripped)} > {MAX_SQL_LENGTH})")

        masked = _mask_literals(sql_stripped)

        semicolon_count = masked.count(";")
        if semicolon_count > 1:
            raise ValueError("Multi-statement queries are not allowed")
        if semicolon_count == 1 and not masked.endswith(";"):
            raise ValueError("Semicolon only allowed at end of query")

        clean_sql = sql_stripped.rstrip(";").strip()

        if not re.match(r"^\s*(SELECT|WITH)\b", masked, re.IGNORECASE):
            raise ValueError("Only SELECT and WITH queries are allowed")

        if SYSTEM_SCHEMA_RE.search(masked):
            raise ValueError(
                "Queries referencing system schemas (pg_catalog, information_schema) are not allowed"
            )

        if DDL_BLOCKLIST.search(masked):
            raise ValueError("DDL, DML, and dangerous statements are not allowed")

        pool = await self._ensure_pool()
        async with pool.acquire() as conn:
            wrapped = f"SELECT * FROM ({clean_sql}) AS _mcp_subquery LIMIT {MAX_RESULT_ROWS}"
            if self._require_isolated_role:
                async with conn.transaction(readonly=True):
                    rows = await conn.fetch(wrapped, *params)
            else:
                rows = await conn.fetch(wrapped, *params)

        result = [dict(row) for row in rows]
        for row in result:
            for k, v in row.items():
                if isinstance(v, memoryview | bytes):
                    row[k] = str(v)
        return result

    async def execute_internal(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        pool = await self._ensure_pool()
        async with pool.acquire() as conn:
            if args:
                rows = await conn.fetch(sql, *args)
            else:
                rows = await conn.fetch(sql)
        return [dict(row) for row in rows]

    async def health(self) -> dict[str, Any]:
        pool = await self._ensure_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT 1 AS ok, current_database() AS db, current_user AS user, version() AS version"
            )
            if row is None:
                return {"ok": False, "error": "no row returned"}
            result = dict(row)
            result["query_isolation"] = (
                "restricted_login_acl_checked" if self._require_isolated_role else "legacy_unverified"
            )
            return result

    async def list_schemas(self) -> list[str]:
        rows = await self.execute_internal(
            "SELECT schema_name FROM information_schema.schemata "
            "WHERE schema_name NOT IN ('pg_catalog', 'information_schema', 'pg_toast') "
            "ORDER BY schema_name"
        )
        return [r["schema_name"] for r in rows]

    async def list_tables(self, schema: str = "public") -> list[dict[str, Any]]:
        rows = await self.execute_internal(
            "SELECT table_name, table_type, "
            "(SELECT reltuples::bigint FROM pg_class WHERE oid = (quote_ident($1) || '.' || quote_ident(table_name))::regclass) AS row_estimate "
            "FROM information_schema.tables "
            "WHERE table_schema = $1 "
            "ORDER BY table_name "
            "LIMIT 100",
            schema,
        )
        return [dict(r) for r in rows]

    async def describe_table(self, schema: str, table_name: str) -> list[dict[str, Any]]:
        rows = await self.execute_internal(
            "SELECT column_name, data_type, is_nullable, column_default "
            "FROM information_schema.columns "
            "WHERE table_schema = $1 AND table_name = $2 "
            "ORDER BY ordinal_position",
            schema,
            table_name,
        )
        return [dict(r) for r in rows]

    async def vector_status(self) -> dict[str, Any]:
        rows = await self.execute_internal(
            "SELECT extname, extversion FROM pg_extension WHERE extname = 'vector'"
        )
        if rows:
            return {"installed": True, "version": rows[0]["extversion"]}
        return {"installed": False, "version": None}
