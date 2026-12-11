# Operator-owned deployment contracts, v1 (#1046)

This is the generic Gateway recovery transport and durable host executor.
It does not itself implement a product's deployment, storage migration or
LKG acceptance semantics. No registration is enabled by default.

## Operator installation

Install the reviewed exact-release `scripts/operator_deployment_contract.py`
as the root-owned non-writable executable
`/usr/local/sbin/gateway-operator-deployment-contract` on an existing approved
SSH target. All ancestor directories must be root-owned and non-writable
by group/other. Install via the trusted operator release path; never execute
an editable candidate or a caller-provided script as root. The MCP service
does not install the host runner, grant sudo, modify host configuration or
register phase executables. Use an operator-approved fixed invocation rule
for this runner, not new generic sudo or shell authority.

The host operator creates root-owned private directories
`/etc/ssh-gateway/deployment-contracts` and
`/var/lib/ssh-gateway/deployment-contracts` (0700 for the latter).
Each contract has a unique lower-case ID, a subdirectory under the first
root, five independently reviewed executable phase files, and a
`contract.json` manifest:

```json
{
  "version": 1,
  "project": "example-service",
  "revision": "<exact 40-hex source commit>",
  "phases": {
    "prepare": "<sha256 of prepare>",
    "apply": "<sha256 of apply>",
    "verify": "<sha256 of verify>",
    "rollback": "<sha256 of rollback>",
    "verify_rollback": "<sha256 of verify_rollback>"
  },
  "timeout_seconds": 30
}
```

All five files must be root-owned regular non-writable-by-group/other
executables with no hardlink, set-ID or symlink. The root-owned manifest
must likewise be a regular, bounded file. Pin the entire installed dependency
bundle and interpreter in the host operator release procedure; checking
the phase executable bytes does not pin arbitrary imported modules.
Use a separate versioned contract ID for reviewed changes, not in-place
modification of an admitted registration.

On the Gateway MCP service, configure
`MCP_OPERATOR_DEPLOYMENT_CONTRACTS` using the existing SSH-target overlay
and operator-owned deployment environment. This JSON contains no credentials:

```json
{
  "version": 1,
  "contracts": {
    "example-storage-v1": {
      "target": "approved-host",
      "project": "example-service",
      "registration_sha256": "<sha256 of exact contract.json bytes>"
    }
  }
}
```

The target must already exist in the private SSH-target registry. No default
target, caller-controlled IP, script path or argv is accepted. A changed
target/registration invalidates the confirmation lease. Absent or malformed
configuration refuses operations; the recovery catalog advertises only the
configured IDs. Existing SSH authentication, command policy, audit and
scope checks apply to every invocation.

## Phase protocol and transaction semantics

The runner passes a single bounded JSON request on stdin with version,
contract, project, revision, phase, and plan_sha256 (null for prepare).
Executables take no caller-supplied arguments. Stdout must be one strict
JSON object with exactly version=1, status, and plan_sha256. The prepare
phase returns ready and the SHA-256 of the private, canonical exact live
plan; apply returns applied; independent verify returns verified; rollback
returns rolled_back; verify_rollback returns rollback_verified. Every phase
after prepare must echo the same plan digest. Raw stdout/stderr, configuration,
credentials and private plan bytes are not returned.

The project-owned implementation must hold/recheck the real deployment
fences, independently check protected resources, enforce exact images,
rollback eligibility, actual health and data policy, and refuse drift.
The generic per-project flock coordinates this executor's registered
operations only; it is not an external intake/Compose/DB maintenance fence.
Prepare must be read-only with respect to the service. In particular,
a positive prepare response is not a permission grant or LKG acceptance.

The host executor revalidates the manifest and open phase files, re-runs
prepare and compares the plan token before dispatch. It fsyncs a private
started journal before apply, writes verified only after independent verify,
and refuses replay on a pending/uncertain result. A separately confirmed
rollback has its own durable states and verification. No automatic rollback
or automatic repeat after a lost response. The v1 journal intentionally
allows only one recorded operation per project: other v1 registrations
cannot bypass unresolved work or roll back across a newer operation.
Never remove state to force a retry.

## Explicit successor of an uncertain journal

A separately reviewed version 2 registration can continue a recorded
uncertain operation. It uses a **new contract ID**, its own pinned phase
programs and the same project ID. The manifest has the v1 fields, with
`"version": 2` and the additional object:

```json
{
  "predecessor": {
    "contract": "<previous contract ID>",
    "registration_sha256": "<previous exact manifest digest>",
    "plan_token": "<previous recorded plan token>",
    "journal_sha256": "<SHA256 of exact previous private journal file bytes>"
  }
}
```

The operator must review the actual application-specific evidence and
recovery semantics before installation. The successor is not permission
to replay the previous operation: its own prepare/apply/verify and
rollback phases must qualify the observed state and perform the precise
safe continuation. A manifest cannot select caller-provided commands.
The predecessor's private journal is never edited, deleted or marked
verified by a successor. Only state `uncertain` is eligible; a verified,
rolled-back, merely started, or unresolved rollback record is not silently
reclassified. This does not implement recurring release archival.

Under the existing per-project lock the executor checks the predecessor's
exact bytes, registration digest, token and project. A successor journal
records that immutable link before apply. A bounded linear chain of up to
32 predecessors is supported, checking every ancestor on prepare,
apply and rollback. Any missing, changed, cyclic or unrelated journal
refuses the action. Once a successor has recorded its own journal, neither
the old contract nor a sibling successor may execute or roll back across
it. A lost response is still reconciled via status, not by replay.
The wire request/receipt and MCP allowlist remain version 1; the manifest
SHA-256 binds the successor specification. Historical status remains
readable and never claims live health or LKG acceptance.

## Explicit successor of a verified journal

A distinct protected-dependency operation after a completed operation must
not reuse its contract or clear its journal. A version 3 host registration
has the version 2 fields and requires the additional predecessor field
`"status": "verified"`. The recorded predecessor must actually be
`verified`, and its exact bytes, token, registration and project must
match under the same exclusive project lock. Version 2 links continue to
require `uncertain` and cannot contain the new status field.

Mixed v2/v3 linear histories are checked in full. An unresolved, rolled-back
or merely started journal cannot be admitted as a verified predecessor.
The old record stays byte-identical; old and sibling contracts cannot apply
or roll back across the new record. A verified predecessor is historical
evidence, not a live health attestation or permission to mutate a different
dependency. The new independently reviewed phase bundle must establish
its own actual current service, protected identities, maintenance fence,
rollback eligibility and approval. The existing public receipt stays v1.
No new MCP operation, privilege, or caller-controlled path is introduced.

## Existing MCP interface

Call `docker_recovery_catalog`, then
`docker_recover_deployment` with contract `operator-deployment-v1` and
parameters `{"contract_id":"example-storage-v1","operation":"apply"}`.
This prepares one high-risk action under mcp:docker:admin. Existing
`confirm_operation` scope and authenticated owner checks apply. The plan
token is an identity digest, not a credential and not an independent
authorization. Rollback uses operation=rollback and a separate confirmation.
Operation=status reads the durable journal without requesting confirmation.
It reports recorded history, not a fresh live health check. SSH transport is
bounded to 120 seconds; if an operator phase exceeds transport time, reconcile
with status, never reissue apply/rollback based on a timeout. Even a verified
receipt always returns accepted_lkg=false and authorizes_mutation=false.

## Site Audit #1046 integration

The owner has explicitly approved fresh empty artifact/staging storage:
Site Audit has not been used and old artifacts do not need recovery. The
prepared durable root is /media/1TB/site-audit-data. Do not require backups of
the old artifact/staging directories and do not resurrect candidate paths.
The existing PostgreSQL/CRM data and protected dependencies remain out of
scope.

This generic executor is a prerequisite, not a Site Audit cutover. Site
Audit must supply the independently reviewed phase bundle for the
fresh-empty storage mode, using its current exact source contracts
(`check_candidate_storage_mounts.py`, `check_site_audit_storage_cutover.py`,
the isolated Compose smoke and LKG documentation). The bundle must pin
five exact targets/images, six old/new binds and preserved anonymous volume,
fixed permanent directory identities/owners/modes, unchanged protected
resources, verified canonical replacement and rollback config, actual
health/bootability, durable operator evidence and no old direct references.
The original byte-copy stage is not applicable when source paths are absent
and the owner has approved empty data. Neither the generic runner nor a
successful unit test substitutes for that bundle, host installation,
confirmed execution, separate LKG requalification or orphan cleanup.
