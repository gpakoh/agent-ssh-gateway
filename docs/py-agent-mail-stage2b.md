# Agent Mail stage 2b: authenticated mailbox projections (#1202)

Internal mail access primitives, built on the existing PostgreSQL store and
MCP OAuth provider. No new service, credential, database, route or public tool
registration in this slice. Stage 2a prepares a separate generic SQL login;
its production activation and all-plane isolation acceptance remain required.

## Identity and grant

The pilot uses explicitly provisioned durable static mail-agent records, not
ordinary OAuth consent, environment fallback, shared client_id or a claimed
sender project. For every request the future adapter resolves an actor from
the SDK authenticated AccessToken and a fresh exact matching TokenStore
record. Both records must hold the required mail capability, and neither may
mix mail and general execution scopes. Missing, duplicate, malformed, expired
or revoked records fail closed. The domain-separated opaque principal derives
from the canonical stored token hash; operator provisioning can derive the
same key without obtaining the raw bearer. This is not a grant. MailStore
still checks the explicit (principal, project) grant inside its transaction.
Rotation changes the principal and requires deliberate grant rebinding.

A durable token revoke blocks subsequent identity resolutions even if the
OAuth provider still has an old cached token. This is a point-in-time check,
not a transaction spanning the file token store and PostgreSQL; an already
admitted operation can complete. DB grant revocation uses the same grant-row
lock as MailStore operations. Public transport must re-resolve actor for each
operation, not cache it or accept it in user input. Reply requires both read
and send scopes and the matching DB grants. No automatic migration of existing
OAuth clients into mail permissions.

## Read and notification projections

open_message allows only a participant with a read grant; missing and foreign
message IDs return the same denial. It does not mark a message read or ack a
task. unread_summary authorizes the target mailbox and returns its exact
unread count and up to 10 sender project names (default 5), plus truncation
state. Count and sender projection come from a single SQL statement snapshot.
No subject, body, message ID, principal or request key in the summary.
Denied, timed out and unavailable summaries must not be presented as zero.
Future Gitea response enrichment must be best-effort, bounded, scoped to the
actual registered project, and preserve the original tool contract.

## Explicit mail toolset qualification

`examples/mcp_server/mail_tools.py` registers six actual FastMCP tools on
an explicitly supplied empty toolset: mail_inbox, mail_open, mail_send,
mail_reply, mail_ack, mail_summary. It is not invoked by production startup
and does not create a service, listener, token or DB pool. Typed bounded
requests contain the requested project, not the principal. Identity and
the explicit DB grant are checked on each operation. Replies check both
SDK and durable scopes in one identity observation; the DB read grant
must hold even for an idempotent reply replay. Inbox pages contain metadata
only (max 50), next_sequence and page_full; bodies require explicit open.
Read/ack remains separate. Domain errors are sanitized MCP isError results;
unexpected write failure is an unknown outcome, not proof of no mutation.
Use the same request key for send/reply reconciliation, inspect message
receipts for ack. No automatic retries or task acceptance.

Native Fleet PostgreSQL coverage includes real FastMCP registration and
call_tool on an isolated in-process instance using the actual provider,
SDK auth context and two explicit fixture grants: send, duplicate, inbox,
open, summary, ack, reply, impersonation denial and revoked token denial.
The dedicated mail HTTP composition seam (mail_http.py) now uses the
existing OAuth provider and fresh durable record validation at SDK HTTP
admission and independently at each handler. It exposes only the six mail
tools, uses stateless JSON responses, requires explicit hosts/origins, and
has no query-token fallback or OAuth issuance endpoints. Its ASGI tests
cover general/mixed/unknown/revoked credentials, listing, invocation,
host/origin denial and cached-token revocation. Native PostgreSQL coverage
also exercises the HTTP send/replay/inbox/open/summary/ack/reply flow
through the SDK middleware with two fixture credentials and project grants.
This is isolated HTTP/ASGI qualification, not an active production route
or network acceptance. The public proxy now reserves /agent-mail and all nested paths: without
an explicitly supplied mail app it returns 404 locally, never forwards
them to general MCP. Explicit composition binds only /agent-mail/mcp to
the dedicated SDK app and owns its lifespan on the public proxy event
loop. It rejects query parameters, duplicate Authorization, and use in
legacy token mode. Other mail namespace paths are not OAuth issuance
endpoints. The executable OAuth proxy now resolves explicit optional
MCP_AGENT_MAIL_ENABLED configuration before starting the private listener
and owns the qualified runtime and SDK lifespans in dependency order.
Default startup remains disabled and allocates no mail resources.
See py-agent-mail-sql-isolation.md for the required dedicated writer and
actual generic query DSNs. Before enabling, establish actual all-plane
SQL isolation, independent static fleet allowlist separation, operator
provisioning and rollback protection. Startup wiring alone is not
authority to provision real credentials or private messages.
Do not attach these handlers to the public general-purpose registry.

## Remaining exposure gates

Do not issue mail-agent credentials or add mail scopes to ordinary OAuth
SUPPORTED_SCOPES/DEFAULT_SCOPES/full profiles yet. Current MCP public proxy
has off/audit/enforce modes; the internal shared FastMCP listener also has a
separate transport path. The common tool registry now denies every credential bearing a reserved
mcp:mail: scope before either synchronous or asynchronous handler admission,
including mixed scopes and irrespective of optional proxy enforcement.
The shared private listener reuses these guarded wrappers. This is a
deny-all preparation, not mail tool exposure. The public forwarding proxy
also rejects resolved reserved mail scopes before its optional scope policy
and before parsing the request body. ASGI regressions exercise ordinary,
batch, malformed, stream/session and fleet-route requests, including mixed
scopes, with no upstream calls. This only covers credentials recognized by
the proxy resolver; the standalone fleet services have independent static
token allowlists and are not authenticated by that resolver. Before issuance,
qualify a dedicated mail-tool allowlist, strict credential resolution and
route binding, separation from legacy/shared fleet tokens and authenticated
OAuth context without fallback. Keep the mail API disabled until all
production isolation checks pass. Provision only
approved registered-project grants through the operator path. Restrict
generic SQL diagnostics to explicitly reviewed data; avoid blanket table
grants (SSH sessions, audit, webhooks and mail are sensitive). Do not log
message content, raw credentials or token hashes. Rollback must not expose
private mail through legacy query or tool paths. No public activation here.

## Qualification

Local tests use synthetic durable token records and actual provider/SDK
auth context, including cached-token revocation and mixed-scope rejection.
Native Fleet PostgreSQL tests exercise the summary/open behavior and the
complete authenticated two-project request/reply/ack flow with explicit
fixture grants; no skipped tests accepted in that job. This is an isolated MCP dispatcher/backend
integration test, not a live HTTP MCP tools/call or production pilot.
