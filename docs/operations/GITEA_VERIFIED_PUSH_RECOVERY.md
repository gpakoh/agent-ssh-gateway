# Verified Gitea push: recovering a delayed or ambiguous result

Applies to `gitea_push_verified_commit` (Gateway Issue #973). This runbook
does not authorize any changes to the target project's branch or candidate.

## Why absence is not a retry lease

An API/client timeout or `MUTATION_OUTCOME_UNKNOWN` can occur after the trusted
Git receive-pack operation has started. Several immediate `get_branch` calls
can still report the previous SHA or HTTP 404. This is **not proof** that the
push never applied. During Gateway PR #976 a feature branch became visible
with the exact expected commit after earlier negative Gitea branch reads.

Do **not** re-run an ordinary `gitea_push_verified_commit`, force-push,
delete/recreate the branch, or recreate the candidate solely because the
branch is absent or stale. Preserve the exact candidate, commit, base SHA,
repo/ref, and Gateway request ID.

## Safe, non-mutating reconciliation

1. Independently read the exact destination ref, not a filtered history or
   cached branch list, and compare with the original `expected_head_sha`.
   A positive match may be qualified; absence, error, and conflicting SHA
   remain **unproven**.
2. After a positive observation, call the same verified-push tool with the
   **same registered project, owner, repo, destination branch, expected base
   and head, allowed files and required checks**, plus `reconcile_only=true`.
   The mode reruns the ordinary candidate checks, then performs read-only Gitea
   branch verification. It is explicitly forbidden from calling Git push,
   including when the branch is absent or changed.
3. Only `ok=true`, `outcome=already_published`, `verified=true`,
   `checks_verified=true` and exact `remote_observed_sha` attest the existing
   publication. `mutation_started=false` describes **this reconciliation
   call**, not whether the earlier ambiguous push created the branch.
4. When the state is missing, changed, protected, inaccessible, or the
   candidate proof drifts, preserve the candidate and return to the operator
   with `CHECK_FAILED` or the relevant typed denial. An uncertain or negative
   read must never authorize a second push. An authorized Gitea receive-pack
   / ref-update audit and an exact no-mutation receipt are required before
   reconsidering a new mutation in the absence of a positive HEAD.

## Durable Gateway intent evidence (new mutations)

Before starting the trusted Git subprocess, Gateway writes an append-required
`mcp.gitea_verified_push_intent` audit event with a random correlation ID,
exact owner/repository/ref, original and expected SHAs, and authenticated
Gitea username. Tokens, Git credential headers, raw stderr, verification
commands and host paths are **never** included. If the audit sink is
unavailable, Gateway returns `AUDIT_UNAVAILABLE`,
`mutation_started=false` and performs **no Git push**.

When execution reaches terminal handling, Gateway attempts an append-required
`mcp.gitea_verified_push_outcome` audit event with the same correlation ID and
one of `remote_exact_head_verified`, `local_pre_mutation_failure`, or
`remote_postcondition_unproven`. Responses containing `audit_intent_id` also
report `audit_outcome_persisted`: true only after the required append (including
fsync) succeeds, false when persistence is unproven. Failure of this terminal
write does not undo a verified publication, convert unknown into a retry
lease, or change an independently proven pre-transport failure. A successful
terminal append records the observation, not an atomic receive-pack receipt.

When a managed Git subprocess fails and the exact remote postcondition is
unproven, the outcome event and error details can include `transport_failure`:
`{"kind":"timeout"}`, `{"kind":"os_error"}`, or
`{"kind":"nonzero_exit","exit_code":128}` (the numeric code is the actual
subprocess observation). These bounded categories contain no raw stderr,
paths, credentials, or remote messages. They do not prove receive-pack
nonapplication, even for an OS error. Unknown failures omit the field.

For an unkeyed request whose entire response is lost, only an authorized
operator may inspect Gateway audit records by exact owner/ref/SHA and incident
time. Missing terminal evidence or a present intent **does not prove the
remote write failed or succeeded**. This audit evidence is prospective; it
cannot invent a receipt for Supervisor #248 or earlier ambiguous requests.

## Opt-in operation receipt

On a new reviewed mutation, preserve a unique caller-chosen `operation_key`
(8–128 characters, letters/digits and `_.:-`, beginning with a letter or
digit) together with the exact delivery contract. Pass the key to
`gitea_push_verified_commit`. The key is bound to the authenticated caller
and a hash of the normalized project, repo, branch, base/head SHAs, allowed
files and required checks. The existing verification and durable intent
guard still apply. Raw checks, tokens and paths are not written to the
operation receipt.

The private journal under the configured audit directory fsyncs a
single-use record before verification, and advances it to `dispatching`
with the audit intent ID before the Git subprocess is scheduled. Its
per-key lock prevents a concurrent duplicate invocation. A used key
cannot start another push, even after cancellation or process restart.

After an ambiguous response, call the same tool with the **same key and
exact contract**, `receipt_only=true` and `reconcile_only=false` (default).
This mode performs no verifier or remote Git/API operation. It returns
the following observed receipt states:

- `not_found`: no record in this configured journal, not proof of no push.
- `started`: verification-phase record, no terminal observation.
- `dispatching`: pre-transport intent was recorded, actual remote effect
  remains unknown without terminal evidence.
- `terminal`: the saved typed result, including the audit intent ID,
  exact observed head if any, and audit outcome persistence flag. When available
  for an unknown managed-push outcome, the same bounded `transport_failure`
  is saved and returned without replay. Older receipts remain readable; a
  pre-diagnostics server may fail closed with `RECEIPT_UNAVAILABLE` on a newer
  diagnostic-bearing receipt after rollback. Preserve it and restore a
  compatible reader; never delete it or retry the mutation.

A cooperative cancellation caught before the trusted adapter even attempts
its dispatch callback records `terminal` with `CANCELLED_BEFORE_DISPATCH`,
`mutation_started=false` and `mutation_occurred=false`, if persistence
succeeds. The original cancellation still propagates. A callback attempt,
hard process interruption or persistence failure can leave an unfinished
receipt. No existing unfinished receipt is repaired or reclassified by this
behavior, and the same operation key remains single-use.

The receipt is historical, not a fresh remote-ref attestation:
`current_remote_state_verified=false`, `authorizes_mutation=false` and
`replay_allowed=false` apply to every state. Do not infer safe-negative
evidence from any missing or unfinished receipt. A terminal result can
itself contain an unknown remote effect. Confirm publication through the
independent exact-ref procedure above (omit the operation key for the
explicit `reconcile_only=true` call).

An ordinary keyed response reports `operation_receipt_persisted=true`
only after the terminal record append/replace and fsync succeed. A failed
terminal write is reported separately and never reverses the observed
remote outcome. A later read observes the available journal record; it
cannot prove that a previously failed fsync succeeded. The same-key
mutation is refused with `OPERATION_KEY_ALREADY_USED` or `OPERATION_BUSY`;
a changed contract with `OPERATION_KEY_CONFLICT`; a different caller
with `AUTH_ERROR`; invalid or unavailable journal evidence with
`RECEIPT_UNAVAILABLE`. None is a retry lease. Do not choose a new key to
bypass an ambiguous operation or delete its receipt.

## Offline evidence for an interrupted pre-dispatch writer

For the audited v1 writer implementation, the trusted host operator can use
`scripts/verified_push_pre_dispatch_recovery.py` to qualify one exact incident
without starting a verifier or a Git mutation. First independently establish
the original deployed writer build, live observed build, and continuity of
the private audit volume and authoritative bare Gitea repository (no restore
or privileged modification). Recover the original normalized contract and
validate the caller and contract through the ordinary `receipt_only` mode.
Pin the original record SHA-256, lock and receipt inodes, receipt ctime,
exact destination ref, previous/head SHAs and complete server reflog SHA-256.
Supply those observations and the exact normalized contract JSON to the
offline command; never put credentials in the contract.

The command recognizes only explicitly qualified writer source blobs. For a
Gateway self-publication incident, pass the canonical absolute path to the
authoritative `agent-ssh-gateway.git` bare repository as `--repo`. For another
project in the same Gitea owner namespace, `--repo` must identify that target
repository and `--writer-repo` must identify the separate canonical absolute
`agent-ssh-gateway.git` bare repository in the same owner directory. The operator
must independently attest both repositories and their storage continuity;
a matching path name alone is not provenance. Both references must be
non-shallow bare repositories; aliases, symlinks, different owner directories,
and changed directory identities are refused. Writer build commits and the
qualified source blobs are read only from the Gateway repository. Target
ref, reflog and expected-object absence are checked only in the target
repository; never copy writer objects into the target to satisfy this proof.
The result explicitly reports `writer_reference_separate`. Writer and observed
builds must each match a complete reviewed source-blob tuple; arbitrary mixtures
of individually known blobs and unknown combinations still refuse. The reviewed
snapshots cover the original barrier, its cooperative pre-callback cancellation
handling, and the subsequent adapter-only branch-deletion changes. The operator
must still independently attest which build wrote the original receipt.

The command requires the existing exclusive operation lock, exact unchanged private
receipt in `started`, no audit intent ID, a complete continuous reflog from
branch creation with no expected-head update, the exact unchanged ref and
an absent expected Git object. Any mismatch, busy/missing lock, unknown
writer, `dispatching`, terminal or incomplete evidence is refused. It never
creates a lock, rewrites a receipt, changes a ref or invokes push.

The output `pre_dispatch_recovery_evidence_verified` is an independently
qualified observation for operator adjudication, NOT the original terminal
receipt or a retry lease. Attach it to the existing incident. The original
key remains consumed. This helper does not establish historical deployment
or storage continuity by itself, does not authorize a fresh key, and does
not change the recovery gate above. Acceptance of an independent
no-mutation adjudication in place of the missing original terminal receipt
requires an explicitly approved recovery contract; do not self-authorize
an exception using this output.

### Separate Gateway and Gitea operator evidence

For an exact authenticated `receipt_only=true` request in `started`, the
Gateway additionally returns `pre_dispatch_evidence`. A successful
`locked_started_snapshot` is sampled while holding the existing **exclusive**
writer lock, with the original caller, contract and expected HEAD already
validated. The reader opens the private directory and existing files
read-only, refuses aliases, unsafe modes/links, contention and changes, then
rechecks descriptor/path identities. The result contains only the receipt
SHA-256, exact contract/head, lock/receipt inodes and ctime, and journal
device/inode. Integers used as identity pins are decimal strings so that a
JSON/JavaScript round trip cannot round nanoseconds. It never returns the
raw receipt, actor fingerprint, filesystem paths or arbitrary journal data.

A missing, contended or changed snapshot reports `unavailable`. The legacy
`operation_lock_observation` is still a separate non-atomic sample; use the
new snapshot for pinning only. No snapshot is emitted for terminal or
dispatching records. A successful snapshot still has
`current_remote_state_verified=false`, `authorizes_mutation=false`,
`replay_allowed=false`; it neither attests historical storage continuity
nor certifies remote nonapplication.

When the Gateway journal and Gitea storage are administered separately,
the operator does **not** need to expose either private store to the other
service or to the agent:

1. Obtain the exact caller-bound `locked_started_snapshot` through the
   original key and contract. Retain the full structured result.
2. On the authorized Gitea host, use the reviewed offline script with
   `--remote-only --attest-continuity`, the exact normalized contract,
   operation key, previous/head/ref and the independently established
   writer/observed builds. Pass the canonical target and writer bare
   repositories. The flag is the operator's attestation of actual
   historical deployment and storage continuity, not an automatic proof.
   The script checks complete continuous branch reflog, unchanged exact
   ref, absent expected object and both qualified writer tuples. It
   neither needs nor accepts `--journal-root` or any journal pin in this
   mode. The result is **remote evidence only**, with
   `journal_evidence_verified=false`.
3. Obtain a fresh caller-bound snapshot with the same original key and
   contract. Require both successful snapshots to match **all** identity
   pins, and the Git observation to match the exact contract SHA, original
   operation key and expected head/ref/base. If any evidence differs,
   is unavailable, or operator continuity cannot be established, HOLD.
4. Record the two snapshots and the Git observation in the existing
   incident for independent, explicit operator adjudication. This
   split observation is not a single cross-service transaction. It is
   not an original terminal receipt, does not authorize replay and does
   not change the original key or any ref. Do not select a replacement key
   until the existing recovery approval gate has accepted this exact
   incident.

For an authorized host operator who already has access to both private
stores, `--collect-pins --attest-continuity` collects the exact receipt,
lock and reflog pins using the existing filesystem permissions, then
re-acquires the same writer lock through the strict observer to verify
the pins and complete original proof. It refuses mixed explicit/collected
pins, unknown writer protocol, a changed identity or missing evidence.
It creates no files, changes no modes, emits no raw data and grants
no authority. The original explicit-pin invocation remains supported.

Example (run the reviewed script from the merged Gateway revision; all
paths/builds must be independently verified by the authorized operator):

```sh
python3 scripts/verified_push_pre_dispatch_recovery.py \
  --remote-only --attest-continuity \
  --repo "$TARGET_BARE_REPO" --writer-repo "$GATEWAY_BARE_REPO" \
  --operation-key "$ORIGINAL_KEY" --contract-json "$EXACT_CONTRACT_JSON" \
  --branch "$FEATURE_BRANCH" --previous "$ORIGINAL_REMOTE_SHA" \
  --head "$EXPECTED_HEAD_SHA" --writer-build "$ORIGINAL_WRITER_BUILD" \
  --observed-build "$OBSERVED_GATEWAY_BUILD"
```

### First publication to an absent feature ref

For an incident where the destination never had a known remote head, the
existing reflog-based modes cannot establish continuity. The separate
`--first-ref` mode observes only **current** absence in authoritative bare
Git storage. Use the same exact contract, target/writer repositories,
operation key and writer builds as above; replace the two mode flags with
`--first-ref --base-ref refs/heads/<default>` and pass the contract's original
base SHA as `--previous` (not an invented remote feature SHA).

The mode requires explicit files-format refs and SHA-1 object storage
(Git with `rev-parse --show-ref-format` support). It refuses a moved default
ref/base, a present loose or packed destination, reflog, expected object,
known relevant lock, unsafe metadata path, Git warning or changed observation.
Two matching observations are still non-atomic. It accepts neither journal
pins nor `--attest-continuity`. The output
`remote_first_ref_absence_observed` has
`historical_continuity_attested=false`, `journal_evidence_verified=false`,
`observation_atomic=false`, `authorizes_mutation=false` and
`replay_allowed=false`. Deleted history or a restored store can look absent;
do not infer a never-dispatched operation, replace its original receipt,
select a new key, or treat a matching result as a recovery approval.
Retain it with the original caller-bound snapshots for independent
adjudication under the same recovery gate. By default, if the original base
moved, the mode refuses rather than substituting the current base.

For explicit current-state observation after the default branch advances,
add `--observed-base-sha <exact-current-default-SHA>` to `--first-ref`.
Keep the original `--previous` and normalized contract unchanged. The new
mode requires the pinned current default to descend from the original base,
checks all literal allowed paths against the complete net tree diff (including
parent/child overlaps, renames as delete/add, mode and submodule changes),
and repeats the absence observation. Unknown, nonliteral or empty scope,
diverged history, relevant changes, external object references or drift refuse.
It reports `observed_base_sha`, `base_advanced`, `scope_unchanged` and a digest
of changed paths; this is not mergeability, a CI result, or historical
continuity. It does not rebase or change the candidate or its receipt.
All existing approval requirements and no-replay flags remain unchanged.

For joint authorized-host collection replace `--remote-only` with
`--collect-pins --journal-root "$PRIVATE_JOURNAL_ROOT"`. Never mount
private storage into untrusted PR CI, expose a raw receipt, change
permissions, or substitute API absence for the authoritative Git check.

Keep journal records as recovery evidence; there is no automatic expiry
or receipt-deletion operation. This is a caller-bound observation journal,
not an atomic Gitea receive-pack transaction. Legacy unkeyed requests
remain compatible and have no caller-keyed recovery record. Client schema
refresh may be necessary to expose `operation_key`, `receipt_only` and
`reconcile_only` before using these modes.

The default `reconcile_only=false` retains the regular verified-push
workflow. It also avoids a duplicate push when it independently observes the
exact already-published HEAD twice, but **do not use default mode to recover a
previously ambiguous push**: a changed or missing head could enter the normal
push path. Use the explicit read-only mode.

This is a bounded positive-outcome recovery slice, **not** a durable
receive-pack mutation journal. The original uncertain Supervisor #248 ref
requires its own authoritative server-side audit if it remains absent.
Clients may need to refresh their Gateway tool schema to expose the optional
`reconcile_only` argument.
