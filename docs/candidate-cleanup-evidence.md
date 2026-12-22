# Candidate cleanup: physical plan fingerprint (read-only)

## Purpose

`candidate_cleanup` refuses removal when `.ai-bridge/current-plan.md`
exists, even when task directories are absent. The error
`WORKSPACE_CONTENDED` includes *physical evidence*, not a verified statement
that an OpenCode task or fleet lease is still active.

Issue #634 records a Business Analytics candidate that is Git-clean and
preserved in an archive branch but remains blocked by this plan file.
The diagnostic enhancement does **not** authorize removal, archive, renaming,
or manual mutation of the candidate.

## New typed diagnostic fields

When `current-plan.md` is an ordinary regular file, the Gateway attempts to
read at most 1 MiB through an anchored directory descriptor, using
`O_NOFOLLOW` and bounded reads. It returns:

- `plan_fingerprint_status=verified`, `plan_sha256` and
  `plan_size_bytes` when the before/after file identity and metadata are
  consistent.
- `plan_fingerprint_status=oversize` for an oversized file;
  `unsafe` for a link or unexpected file identity;
  `unstable` for concurrent replacement/change; or
  `unavailable` when a secure read is not possible.

The plan's content is never included in the tool response. An SHA-256 value
only identifies a **specific physical snapshot**, not whether the plan was
completed. Never interpret a matching hash, an empty `tasks/`, a successful
Git merge, or a missing ephemeral `source.bundle` as proof of terminated
jobs, workers, task attempts, or leases.

## Required before any later terminal-plan clearance

Future code would need a separate audited and explicitly authorized workflow:
prove the exact candidate HEAD, source, branch and preservation ref; obtain
authoritative, fresh evidence that workers, tasks, leases, PR references and
delivery attempts are terminal; bind approval to the exact physical plan
fingerprint; preserve the plan's contents in a safe operator-owned archive;
recheck all evidence within the lineage lock immediately before any mutation;
and fail closed on inconsistency, races, unsafe paths or missing proof.

This diagnostic change implements **none** of those destructive operations.
The existing guarded `candidate_cleanup` behavior remains unchanged.

## Recovery of delivered managed-bundle lineage (#875)

A registered legacy candidate can have a managed Git bundle as its sole
origin but no creation record. `candidate_adopt` supports this case only
when the exact bundle marker matches the server-configured source path and
the deterministic candidate ID, the local base is an ancestor of the
expected HEAD, and an authenticated same-repository closed merged PR
proves that exact branch and HEAD. The PR merge and candidate HEAD must
both be reachable from the live default branch; re-read that branch
after comparing immutable commits. An open PR, unrelated repository,
ambiguous origin or missing default-branch evidence is insufficient.

The bundle path is a marker, not a file to open, republish or trust.
No creation base is fabricated: historical provenance remains unknown.
The recovery only writes lineage metadata under the existing lineage
and registry locks. Check the actual tracked bytes, exact branch and
HEAD, directory identity, local task evidence and registry binding.
Refuse ignored files, extra local refs, non-ancestor tracking refs,
unreachable Git objects, shallow or grafted/replaced history. Reobserve
local state after remote delivery proof. This is a conservative
cooperating-writer check, not an atomic filesystem snapshot.

`candidate_adopt` is metadata-only and idempotent for absent or already
matching metadata. It still fails closed when existing metadata conflicts
with the proven current identity; conflicting metadata is never
overwritten by adoption.

## Guarded reconciliation after legitimate branch reuse (#1265)

`candidate_reconcile_lineage` is a separate admin-only, metadata-only
operation for a clean same-repository candidate whose existing v1
creation metadata has stale mutable `branch`/`head` after a legitimate
branch reuse. It does not delete/move/checkout/reset candidate files or
Git refs, does not change registry membership, and does not invent
creation provenance.

Before any mutation it proves, under the existing source/branch lineage
lock and registry mutation lock: safe candidate root/no symlinked
`.git`, trusted same-repository identity, exact current branch+HEAD,
clean worktree, no active task/delivery evidence, and no cleanup
tombstone. It then rechecks mutable candidate identity immediately
before writing metadata.

Only a valid v1 metadata record is eligible. The recorded v1
`project_id` must still match the deterministic
`_project_id(source_project, original branch, base_sha)` binding and the
recorded `source_project`/`root` must remain the immutable identity
keys. Only `branch`/`head` conflicts are reconciled. Malformed metadata,
v2 records, invalid base SHA, missing metadata, tombstones, dirty/
detached/mismatched candidates, active evidence, or conflicts in
`project_id`/`source_project`/`root` fail closed with no mutation.

The exact complete prior v1 creation metadata object, including any
optional or extension fields, is preserved verbatim as audit-only
historical evidence in `reconciled_creation_metadata` after bounded
strict-JSON validation; it is never reconstructed, filtered, treated
as current identity, or used as cleanup authority. Current metadata
becomes v2 with `lineage_reconstructed=true` and
`historical_provenance.kind=unknown` (no `base_ref`/`base_sha` copied
into current provenance).

The supervisor wrapper requires `mcp:repo` + `mcp:admin`, write mode,
and appends required `mcp.candidate_lineage_reconcile_intent` audit
before mutation. Audit includes candidate ID, expected branch/head, and
a bounded sanitized summary of prior metadata (no raw paths/secrets). If
audit append fails, no mutation occurs. A best-effort success/failure
audit is appended after the attempt.

A subsequent ordinary `candidate_cleanup` still needs its own fresh
delivery, reference, audit, registry, dependency and verifier lease
checks. For these recovered clones it also repeats the local Git
history/ignored-file admission before removal. Adoption/reconciliation
does not remove the clone, bundle, Git refs or verifier cache; no
automatic deletion, remote branch update or change to the trusted-remote
legacy path is introduced.
