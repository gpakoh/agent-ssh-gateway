# Agent Mail stage 2a: generic SQL identity separation (#1202)

The existing generic postgres tools historically use PG_DSN, which in the
production OAuth plane resolves to the owner of the Gateway database. A
read-only transaction and SQL keyword filtering do not protect private
mail from that identity. The Mail store is deployed but has no provisioned
mailboxes, grants or messages. Do not populate it yet.

## Separate query login

Set MCP_POSTGRES_QUERY_DSN in the operator-managed environment of each
active generic PostgreSQL adapter (the OAuth plane in Docker Compose and,
where used, the standalone fleet postgres adapter). It is an independent
connection string, never the Fleet/database-owner credential. No default
password, automatic role creation, new database, worker or service.
The unconfigured legacy mode remains compatible while Mail is inactive.
An explicitly empty/invalid DSN does not fall back to PG_DSN.

Provision a dedicated login in the existing database through the approved
operator configuration path. It must not own the database, be a superuser,
have role memberships, replication, role/database creation or BYPASSRLS.
Grant only explicitly reviewed diagnostic base-table SELECT rights. No rights
on agent_mailboxes, agent_mailbox_grants or agent_mail_messages, including
column grants or PUBLIC grants. Do not grant readable application views,
materialized views, foreign tables or callable application SECURITY DEFINER
functions. Review all callable routines, extensions, FDWs, other databases and
alternate execution planes. Do not grant blanket access to all current/future
tables. Keep credentials outside Git, tool arguments, audit and logs.

In isolated mode every pool checkout executes a fixed catalog preflight.
A missing/unsafe identity or observed direct ACL, view or definer violation
fails closed before caller SQL. Explicit read-only transactions add a
separate guard. Generic SQL pool creation is serialized; no new pool per query.
Health reports restricted_login_acl_checked or legacy_unverified; the first
is a limited observation of the connection's catalog checks, not a complete
security attestation. Privilege changes by an administrator can race checks.
Host/root/DBA capabilities are outside a mailbox ACL boundary. Do not treat
untrusted callers with broad Docker/SSH/admin capabilities as isolated.

## Activation gate

This change only prepares an opt-in path and does not activate Agent Mail,
rotate existing credentials, create production roles or change Fleet's DB
authority. Before provisioning real mailbox grants, establish restricted
identity in every reachable generic SQL plane, prove actual denial of direct
and indirect private reads, and verify existing authorized diagnostic
queries still work. Check all alternative DB access and privilege inheritance
against the deployment. Real Mail adapters must require an accepted
isolation configuration and explicit authenticated project grants.
Until those gates are met, keep real Mail inactive. Do not roll back to
legacy generic SQL once private mail exists; preserve the restricted
credential/disable generic access during recovery.

## Qualification

The existing Fleet PostgreSQL job includes test_agent_mail.py. It uses
synthetic messages and a unique disposable login/schema in fleet_test, proves
direct SQL ACL denial outside the MCP wrapper, CTE/quoted paths, role escalation
denial, owner rejection, warmed-pool rejection after changed column grants,
view/definer exposure and role membership. Existing mocked SQL tests and
adapter configuration tests cover compatibility and no fallback. No production
database or credential is a test target.
