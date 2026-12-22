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
An empty/whitespace-only DSN means unconfigured (same as unset), because
Compose pass-through and .env files commonly materialise an absent
optional DSN as "". A non-empty but invalid DSN does not fall back to
PG_DSN.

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

## Operator role preparation (before any login or private data)

The reviewed operator-only script `scripts/prepare_agent_mail_roles.py --prepare`
uses a dedicated locally supplied MCP_MAIL_PROVISION_ADMIN_DSN, never an
MCP argument or a runtime owner fallback. It prepares two fresh **NOLOGIN**
roles, gateway_query_reader_v1 and gateway_mail_writer_v1, in the existing
gateway database. It never sets passwords, activates LOGIN, changes
docker/.env, or edits pre-existing roles. Do not invoke via generic SQL
or unreviewed host execution. A lost result or existing name requires
read-only reconciliation, not automatic retry or role deletion.

The reader allowlist is intentionally narrow: public.alembic_version
and public.fleet_worker_pool, whose live columns were reviewed. Tables
containing event payloads, outcomes, sessions, webhooks, audit data and
mail are excluded. This may restrict formerly permitted diagnostics;
qualify actual consumers before switching the generic SQL credential.
Writer grants are SELECT on the three mail tables, INSERT on messages
and only the specific UPDATE columns required by the current store
(including can_read for grant-row locking). No grant creation/deletion
via the writer role.

The single transaction refuses nonempty mail tables, existing names,
missing tables, and unexpected effective table/column rights including
PUBLIC grants, schema CREATE, sequence rights and callable user definers.
It does not revoke PUBLIC rights or alter unrelated roles. Actual
database administrators can change ACLs outside this transaction; these
checks are not a perpetual all-plane security guarantee. Native CI
uses the disposable fleet_test schema, proves rollback on inherited
column privilege and refusal on existing mail/role names, checks
NOLOGIN and actual SQL denial via SET LOCAL ROLE. No production
role preparation is performed by tests.

Password setup and LOGIN, configuration publication, alternate Fleet
access checks, rollback compatibility and verified read-only diagnostic
acceptance remain separate operator gates. Do not enable private mail
until all those steps are accepted. Role preparation alone changes no
running service and does not permit a login.

## Operator grant provisioning (before any pilot message)

Role preparation alone grants nobody access. The reviewed operator-only
script `scripts/provision_agent_mail_grant.py --provision --project <project>
--principal <principal> [--can-read] [--can-send]` uses the same dedicated
locally supplied `MCP_MAIL_PROVISION_ADMIN_DSN`, never an MCP argument or a
runtime owner fallback. In one transaction it creates the mailbox when
absent and inserts the grant when absent; an identical grant is a
deterministic no-op, while a grant with different capabilities is refused
without mutation. At least one capability is required. It never creates a
credential, changes a role/DSN, enables the mail route, or exposes a
runtime/MCP write path: a caller must never grant itself a mailbox. The
principal must be derived from the mail credential's durable record (see
`docs/py-agent-mail-stage2b.md`), not chosen from message input. Run only
through the approved database administration channel; a lost result or
conflicting grant requires read-only reconciliation, not replay or SQL
edits by hand. The native Fleet PostgreSQL test provisions a fresh mailbox
and grant through this script's function, proves idempotent replay and
conflict refusal, and exercises the resulting grant through the real
`MailStore`. Production grants remain an operator gate: provision only
approved registered projects, after the SQL-isolation and credential
gates below.

## Bounded mail runtime composition

The opt-in `examples/mcp_server/mail_runtime.py::mail_runtime` context
owns a writer SQLAlchemy pool on the calling ASGI loop (maximum two
connections, no overflow, bounded connection/checkout/statement/lock
timeouts, parameter hiding, dispose on exit including failed startup).
The caller must run the child SDK lifespan within this context. It does
not share the Gateway process's existing SessionStore across loops or
create a new database/service. The executable OAuth proxy now accepts explicit opt-in startup
configuration. Default startup never creates mail resources.

- MCP_AGENT_MAIL_ENABLED defaults to false. A malformed value is refused.
- MCP_AGENT_MAIL_DSN is the separately provisioned writer connection.
- MCP_POSTGRES_QUERY_DSN must be the actual dedicated reader used by the
  generic SQL adapter. The startup helper takes that captured setting,
  not a second alias. Empty or missing settings never fall back to the
  owner credential.
- Only OAuth mode with a durable provider store and an explicit HTTPS
  MCP_PUBLIC_URL origin may enable this route. The configured host binds
  the dedicated /agent-mail/mcp endpoint; no browser origins are allowed.
- Resolve configuration before starting the private listener. The public
  ASGI lifespan owns the runtime on its event loop, then the child SDK
  lifespan; teardown closes them in reverse order. A requested but failed
  preflight fails startup rather than silently reverting to legacy mail
  behavior. With the default disabled configuration the route remains 404.

Only mcp-oauth receives the new optional environment settings. This is
startup wiring, not authorization to turn on private mail: keep the flag
false until operator provisioning, all-plane isolation, static Fleet
credential separation, and rollback qualification are complete. No
credentials, role changes or data should be placed in Git or Issue
comments.

Both the actual configured generic query DSN and a separately provisioned
mail writer DSN must be explicit, use distinct logins on the same host,
port and database, and have no URL query overrides in this pilot. The
context reuses the actual restricted generic SQL identity guard on one
short-lived read-only connection; compares observed database OID, server
address/port and all three existing mail table OIDs against the writer;
rejects privileged or member writer roles, schema CREATE, mail-table
ownership and missing required writer privileges. No migrations, GRANT,
role creation, credential issuance or automatic fallback. Configuration
and connection errors are sanitized.

The minimum current writer permissions are schema USAGE, SELECT on the
three mail relations, UPDATE(last_sequence) on mailboxes, INSERT and
UPDATE(read_at,ack_at) on messages, plus a column UPDATE privilege on
grants because the current store uses SELECT FOR UPDATE to fence grant
revocation. The grant-lock requirement is an explicit trusted-runtime
authority, not permission for an MCP client to edit grants. Do not grant
the writer unrelated tables, role membership, DDL or DELETE. The runtime
checks required rights and selected role restrictions, not a complete
inventory of all excess privileges. Endpoint/catalog comparison is a
point-in-time observation, not cryptographic database identity or proof
of every reachable SQL plane. Operator review, independent static fleet
credential separation, live all-plane denial checks and rollback protection
remain mandatory before production mounting/provisioning.

The native disposable PostgreSQL test provisions unique synthetic reader
and writer roles with bounded grants, exercises actual SDK HTTP mail_send
through the owned pool, verifies the committed message with the fixture
store, and checks startup refusals (privileged reader/writer, reader
column grant drift and missing writer INSERT). It verifies backend
connections close after successful and failed runtime lifespans. Local
tests reject ambiguous or missing DSNs before connecting.

## Qualification

The existing Fleet PostgreSQL job includes test_agent_mail.py. It uses
synthetic messages and a unique disposable login/schema in fleet_test, proves
direct SQL ACL denial outside the MCP wrapper, CTE/quoted paths, role escalation
denial, owner rejection, warmed-pool rejection after changed column grants,
view/definer exposure and role membership. Existing mocked SQL tests and
adapter configuration tests cover compatibility and no fallback. No production
database or credential is a test target.
