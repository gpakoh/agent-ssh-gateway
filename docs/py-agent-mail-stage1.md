# Py Agent Mail: durable storage, stage 1 (#1202)

Owner: Gateway. Reference: OpenCove 0.6.0 (MIT), local
`py_skripts/references/opencove`, commit `32ed09e8562a5a5ac68a690fdbc14f76885e61b4`.
This slice is native Python/SQLAlchemy; no OpenCove source copied. See #1202
handoff events 78949/78951 for the complete Mail, Workspace and MFA design.

## Contract and trust boundary

A mailbox is an explicitly provisioned canonical registered project. A grant
binds a verified opaque principal to that mailbox, with independent read/send
permissions. No grant follows from merely knowing a repository name or having
generic Gitea access. MailActor is an internal trusted adapter value, not a
public request model. Provisioning, authentication adaptation and real tool
exposure are intentionally deferred; no production grants are installed here.

Each immutable message has a sender, recipient, per-recipient sequence,
thread, optional parent, priority and a bounded subject/body. The sender
project plus request key is unique. An exact replay by the same principal
returns the existing message; conflicting payload/identity is denied. Replies
are addressed back to the original sender and require read permission. Incoming
messages are ordered by the recipient's committed sequence. Lock both mailbox
rows in a canonical order before advancing the sequence and committing the
message; the sequence cannot expose a later commit while a lower one is still
uncommitted. Grant revocation must update the same locked grant row. A failed
transaction consumes no sequence. The committed message is itself the durable
inbox entry; no independent volatile notification queue is required for polling.
Read and acknowledgement are explicit recipient-only operations; acknowledgement
does not accept a task. MailView excludes principal and idempotency metadata.

## Operations and rollout

Alembic revision 007 is additive, using the existing Gateway PostgreSQL
database and migration chain. No new server, database, worker, scheduler or
dependency. Do not downgrade by dropping mail tables: roll back the application
binary and preserve the additive schema. Migration failure must not be hidden
by automatic create_all. No new routes, tool permissions or auto-delivery in
stage 1. Before exposing any of them, qualify principal/project binding,
recipient registry admission, quotas/rate limits, retention, metadata-only
audit, bounded notifications, real MCP request/reply/restart, and browser MFA.
No message body in audit logs. Messages are untrusted data, not authority to
execute commands. Historical Gitea issues remain unchanged.

## Verification

The existing Fleet PostgreSQL job runs the migration and transactional tests
in a unique schema of its dedicated disposable fleet_test database, with
zero skips required. Ordinary local verifiers may skip these DB cases when
FLEET_TEST_PG_DSN is absent; such a local pass is not PostgreSQL acceptance.
No production database is a test target.
