# Managed candidate: single untracked file discard (#651)

The new candidate_discard_untracked_file action clears ONE explicitly named
untracked regular file from a registered managed candidate, preserving its
bytes first. It is not generic rm, does not remove source repos, and does not
replace the independent candidate_cleanup delivery/provenance guards.

The action is mcp_client_write only and requires mcp:repo AND mcp:admin.
Arguments: exact project_id, expected_source_project, expected_branch,
full lowercase expected_head_sha, safe project-relative ASCII relative_path
(maximum six components), full lowercase SHA-256 expected_sha256, and
expected_size (0 through 1 MiB).

## Safety guarantees

- Under source+branch lineage AND registry mutation locks, verify exact
  candidate clone registration, metadata, current HEAD and branch. Git status
  must contain exactly the one untracked file and no other changes.
- Refuse active task/delivery evidence, inbound clone dependants and any
  open Gitea PR reference. Verify Gitea references twice. Unknown state
  refuses mutation; required destructive-intent audit must be durable.
- Walk relative parents by no-follow directory handles. Reject symlinks,
  foreign ownership, hardlinks, nonregular files, unsafe path components,
  wrong size, SHA mismatch and changes during a second read.
- Write and fsync exact bytes to owner-only 0600 persistent archive under
  the server-controlled workspace-registry journal root, keyed by immutable
  archive_id, before attempting removal. Verify archive contents.
- Atomically quarantine the exact entry within its own directory; verify
  inode, size and SHA again before unlinking. If a concurrent modification
  is detected, restore original pathname when safe. No shell delete and
  no recursive deletion; archive is retained after successful discard.
- No successful file discard authorizes future candidate_cleanup or
  cleanup of unrelated dirty candidates. Normal guards remain independent.

## Recovery / acceptance

The receipt provides archive_id, archived_sha256 and size. If the operation
is interrupted, inspect the persistent archive, audit and candidate status
under operator authority. A pre-existing archive (even when its SHA and bytes
match) denies repeat discard: a new file at the same path could otherwise be
removed by replay. A leftover quarantined untracked file is evidence;
do not rm -rf or blindly retry an unknown outcome. Archives are not pruned
automatically.

Contract tests include real Git/filesystem candidate fixture success and
refusals for other work, symlink, hardlink, wrong digest/size/branch,
unsafe path, live reference/audit failure, archive collision and concurrent
post-quarantine writer. MCP adapter coverage includes admin scopes and
write-only registration.

A server tool registry update alone does not guarantee an older MCP client
can call the new action. Refresh the client tools/list and separately obtain
live tool and archive acceptance after successful CI, merge and deployment.


## Exact untracked batch (#1012)

The separate `candidate_discard_untracked_files` action accepts 2–16 files
(up to 8 MiB each, 16 MiB combined). The original single-file action, including
its 1 MiB limit and legacy handoff exception, is unchanged. The new action is
write-mode only and requires BOTH `mcp:repo` and `mcp:admin`.

Supply the registered candidate ID, source project, branch, full HEAD SHA,
`expected_index_sha256` and `expected_status_sha256` from a fresh
`info(project)`, and a list of objects with exactly `relative_path`,
`expected_sha256`, and `expected_size`. The NUL-delimited status must match
the full requested untracked set; duplicates, tracked changes (including
hidden tracked edits), unsafe paths, extra untracked files, active evidence,
inbound dependencies, and unknown or open PR references deny the operation
unless the explicit exact delivery-PR contract below is supplied.

Under the existing lineage and registry locks, the batch additionally holds
Git's own exclusive `index.lock` for its real managed index. An existing lock
or alternate index path refuses the operation before archival. Read-only Git
observations disable optional index updates. Ordinary Git index writers are
excluded throughout archive/quarantine/removal; the lock identity is checked
before mutations and only the operation's own lock is removed. A lost or stale
lock requires explicit reconciliation, never blind deletion or replay.
A required audit binds every path fingerprint, size and digest. An exclusive durable operation plan records
the exact candidate/index/status lease, all archive IDs and quarantine names.
Every file is archived and verified, including directory fsync, before any
original entry is moved. The operation rechecks identity and references, then
quarantines and verifies the entire set before the first final removal.
Quarantine and archive operations do not constitute a multi-file atomic
transaction. The final status, index and HEAD are rechecked and a durable
completion receipt is written before reporting success.

On interruption or failure after the plan is prepared, the error includes
`operation_id`, observed removed paths, and `partial_or_unknown`. Recover
only under operator authority from the persistent plan, archive bytes and
actual path state; never replay an ambiguous operation. Restoration attempts
never overwrite a newly created original pathname. An archive/plan collision
refuses replay even when content is identical. Archives remain private and
are not automatically pruned.

At the real MCP dispatch boundary, batch maintenance acquires an exclusive
process-local admission slot. Other registered invocations hold shared
slots until their actual handler (including synchronous worker execution)
finishes. Conflicts return retryable WORKSPACE_CONTENDED before invoking the
handler. Health and tool/skill discovery remain available. Cancelling a
transport does not release a running handler's slot; detached asynchronous
handlers are retained until completion. Direct internal Python calls are
not the protocol admission boundary.

The batch also holds an exclusive nonblocking flock on the real candidate
directory inode. The common workspace file write/edit/patch functions hold a
shared lock on the enclosing managed clone for their full operation. This
covers cooperating REST and MCP file writers even across processes and
registered aliases of the same directory, without creating a worktree lock
file. Contention returns HTTP 409 / WORKSPACE_CONTENDED before mutation;
normal writes resume when the file descriptor closes. The common binary
asset publisher uses the same shared admission before creating parents or
writing bytes. REST uploads, chunked MCP finish, and publication of converted
media return retryable contention before filesystem mutation; a denied finish
retains staged bytes for status and safe retry. Media conversion may already
have completed on its isolated worker, but cannot publish into the candidate
until maintenance has ended. The transactional registered-project patch
endpoint also participates: shared admission covers reading and verifying
preimages, backups, all writes and rollback/cleanup. Dry-run preview remains
read-only and available during maintenance. A denied mutation returns HTTP
409 / retryable WORKSPACE_CONTENDED before any file is changed. Both preview
and actual patch application reject multiple diff records resolving to the
same destination before reading preimages or creating artifacts. Patch staging
and backups use exclusive creation. On a failed step, only this operation's
own artifacts are removed after successful rollback and unchanged target
observation; an ambiguous target or failed rollback retains recovery evidence.
This is not a general stale-artifact sweep or protection from nonparticipating
host writers. Supervisor recovery revalidates its journal under the target
lock before restoring or removing it: an already-removed journal is skipped,
and changed or invalid metadata is retained for a subsequent sweep or manual
reconciliation. Failed journal preparation before target mutation removes
only its own exclusively created artifacts (journal before backup); a cleanup
failure retains remaining evidence, and unconfirmed cleanup durability is
logged. Supervisor single-file integration and recovery of pending journals
also hold shared candidate admission for the full write/recovery lifetime, including journal
creation, rollback and cleanup. Contention is retryable and leaves both the
target bytes and pending journal untouched.

**Scope boundary:** the ordinary single and batch discard open-PR
prohibition remains in force by default. Batch discard alone additionally
supports an explicit `delivery_pr` object with exactly these fields:

- `acknowledge: true` (caller attests external write planes are quiescent);
- `pull_number`: positive integer;
- `head_sha`, `base_sha`: exact lowercase full Git SHAs;
- `base_branch`: exact distinct target branch.

The server requires the remote PR head to be a local ancestor of the pinned
candidate HEAD. The remote base can be newer and not yet imported; the
operation does not merge or publish. It proves one open, unmerged same-repo
PR with exact head/base and current branch tips, no competing references
and authoritative zero fleet counts/leases at all three reference checks.
The remote identity and requested PR contract are bound to required intent
audit; the exact contract is also persisted in the operation plan and
completion receipt. Unknown state, changed PR identity, missing ancestry,
missing acknowledgement, or an active lease denies preservation. All existing
batch locks, scope, archive, rollback, replay and postconditions still apply.
Neither this option nor its receipt authorizes PR/ref mutation, candidate
deletion, or a later push. Single-file and terminal cleanup guards remain
unchanged. Refresh the client tool schema before calling the new option.

## Preserve an inactive legacy plan for an exact open delivery PR (#1082)

`candidate_preserve_delivery_plan` is a separate write/admin-only action.
It accepts no path: only `.ai-bridge/current-plan.md` is eligible, with
no other handoff files, populated task/archive directories or dirty source.
Supply `acknowledge=true`, exact candidate ID/source/branch/HEAD,
index and status SHA256 from fresh info, plan SHA256 and size (at most 1 MiB),
the exact open PR number, remote head SHA, base SHA and base branch.
The candidate must contain both remote commits as local ancestors.
The server resolves the trusted source repository itself. It proves the
same-repository PR's head and base, current remote branch tips, and absence
of other conflicting open PR references using bounded scans. It requires
authoritative zero fleet counts/leases and mandatory intent audit. These
checks run three times, including after quarantine and before final unlink.

The operation holds exclusive MCP invocation admission, cooperative candidate
directory admission and the real Git index interlock. It persists an exact
operation record (including PR identities and quarantine name) and the plan
bytes in the private candidate-file archive before moving the original.
It revalidates the record and archive before quarantine and final unlink.
A durable completion receipt binds the operation and archive IDs; the PR,
Git refs, commits, index and source files are not changed. No candidate
cleanup or subsequent push is authorized by this receipt.

On partial/unknown results, preserve all archive/quarantine evidence.
Repeat the exact original input contract with `receipt_only=true` (no
acknowledgement required) to observe the existing private journal without
dispatching preservation, checking remote references, writing archives or
taking candidate/index locks. The operation ID is derived from the exact
original contract, including the original status hash, even if the current
candidate is now clean or its plan has been recreated.

The observation verifies bounded private regular archive entries, exact
operation identity, plan size/hash and exact completion receipt. Outcomes:
`completed_receipt_observed` (all three verified), `partial_or_unknown`
(prepared record but incomplete evidence), or `not_observed` (no entries
observed). Corrupt, inconsistent or unsafe evidence fails closed.
No plan bytes are returned. This is historical evidence, not an atomic
snapshot, current candidate/PR/lease proof, or a new durability guarantee.
Every observation explicitly denies mutation and retry authority, including
missing evidence. Re-observe current candidate/PR/lease state independently
before deciding any next action. An incomplete operation still requires
operator reconciliation; this mode never resumes or repairs it.
Restoration never overwrites a newly created original. Do not retry an
uncertain operation or delete its lock. Ordinary discard and terminal
handoff archival retain their existing guards.

These gates exclude concurrent registered MCP invocations within one process
and participating file APIs across processes, not arbitrary REST endpoints,
SSH commands, pre-existing detached jobs, external Gitea clients or host-side
writers. The caller must ensure those external write planes are quiescent.
The remote and filesystem proofs are repeated observations, not an atomic
cross-system lease. A live client catalog refresh and owner-side exact
candidate acceptance are required separately from source CI.
