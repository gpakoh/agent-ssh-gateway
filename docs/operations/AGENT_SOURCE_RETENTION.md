# Managed source retention (#1126)

Managed bundles are immutable **byte** inputs, not merely a cache of commit
IDs. The source contract in task.json pins both a source ref and a SHA-256;
fetching the same Git commit later does not guarantee identical bundle bytes.
Dirty review snapshots can also be unique local commits.

## Read-only inventory stage

`examples.mcp_server.agent_source_retention.inventory_source_retention(project)`
is an internal, bounded inventory primitive. It derives paths from
`agent_paths` and the operator-managed source/state roots; it is not exposed
as a public mutation tool. It observes one project, scanning both tasks and
archive metadata. Both base_ref and source_ref are protected, even for
terminal tasks; state alone is not proof that delivery or replay is finished.
The scan additionally pins exact base refs from trusted control-plane
`delivery-contract.json` records in `MCP_TASK_CANDIDATE_ROOT`, even when
worker state is absent. Project and task identities, hashed directory names,
contract version and commit syntax must match. Unknown, incomplete or unsafe
records and an unavailable delivery root suppress review candidates. The
shared entry and metadata budgets include this store.
The physical managed candidate store is also scanned under the same budgets,
including unregistered candidate directories. Version-1 creation records must
match the deterministic project/branch/base identity and relative root.
The source project's base SHA and canonical bundle filename in clone_origin
are conservative pins; foreign canonical filenames are pinned as well because
mount aliases may identify the same bytes. Unknown entries, incomplete or
legacy provenance, and inaccessible metadata suppress review candidates.
The candidate scan continues collecting independently validated pins and
bounded blocker counts instead of stopping at the first uncertain entry.
`candidate_scan_complete` indicates only that enumeration finished within
the shared budgets; it does not mean all records were valid.
`candidate_records_validated` counts validated creation records, and
`candidate_blockers` lists sorted (reason, count) pairs. Known temporary
directory naming patterns (candidate preparation, registered source bridge,
and remote source staging) are distinguished from other unknown entries,
but names do not prove ownership, age, quiescence, or safe removal. The
staging contents are not read. A blocker still sets `scan_complete=false`
and suppresses every review candidate. Budget exhaustion stops enumeration
and preserves only the observations made so far.
No origin path is opened, no Git command is run by this scan. This is not a
proof of current Git remotes or all registry/rollback references.

Defaults: age threshold 30 days, at most 10,000 directory entries, 64 review
candidates (oldest first), 1 MiB per task record and 32 MiB total metadata.
Counts and allocated bytes describe canonical single-link regular bundle
files only. Other entries are excluded. Incomplete or unsafe task metadata,
missing state directories, and scan-budget exhaustion suppress the entire
review candidate list. No bundle content is read by this stage.

## Operator inventory entrypoint

An authorized host operator can obtain a small JSON summary using the
already deployed `mcp-oauth` container (the bearer-only `mcp-server` does
not mount the necessary state volumes). First independently verify the
deployed immutable image and exact release revision through the normal
release/health procedure. From the trusted operator host, run the fixed
read-only command, replacing EXPECTED_SHA with that verified full SHA:

```sh
docker exec mcp-oauth timeout 30s /app/.venv/bin/python -B -m examples.mcp_server.agent_source_retention --project agent-ssh-gateway --expected-build-sha EXPECTED_SHA
```

This is not a new MCP tool or a grant of Docker/SSH authority. Do not use
another execution plane to bypass a denied operation. The entrypoint compares
the expected revision with the image's BUILD_SHA, validates an exact local
project against the current operator registry, and uses the existing
configured roots and default scan budgets. BUILD_SHA is a consistency check,
not independent image attestation. The operator timeout bounds the invocation;
a timeout or missing JSON is an unavailable observation, not an empty store.
Exit 0 means the bounded scan completed; exit 2 with JSON means refusal or
incomplete evidence. The report contains aggregate counts and reason codes,
not paths, source refs, raw metadata, task contents or deletion leases.
The review candidate count is capped at 64; it is not a total eligible count.
Allocation totals are complete only when bundle_inventory_complete is true;
candidate_scan_complete only describes candidate enumeration. Any incomplete
pin scan suppresses review candidates. observation_atomic and
deletion_authorized are always false. Do not schedule repeated scans during
active publication; an exclusive admission conflict is a valid refusal.

## Cooperative source admission

The source project directory inode is the reader/maintenance lock object.
This admission creates no lock file. Committed and dirty publishers, the task
writer from publication through task/delivery metadata persistence, the
worker's private digest-verified copy, managed candidate cloning and
materialization, orphan delivery proof, trusted delivery-contract persistence,
archive moves and trusted retry persistence take shared admission.
Candidate creation retains admission through registry and creation-record
publication, not just through the initial Git clone. The
inventory takes exclusive, nonblocking admission and scans the held
directory descriptor. Legacy unconfigured source storage retains its
normal no-op admission; it cannot be inventoried for retention. Contention
is fail-closed. Directory creation by a publisher does not authorize removal
or replacement of the directory itself.

A complete scan means only that bounded observations completed under this
cooperative admission; it is not an atomic snapshot of all pin stores.
Archive and retry script dispatch holds the source admission until the
synchronous response returns; a lost acknowledgement or older worker still
requires independent reconciliation before destructive maintenance. Trusted
retry remains disabled without the existing supervisor-owned seed and
never-submitted proof. Historical/unupdated workers, external consumers,
current candidate remote/registry and rollback references, dirty-source digest
pins, and archived replay evidence
still require independent proof. A managed candidate may keep a bundle as its origin even after the
initial clone completed. Shared directory admission alone does not serialize
publishers; the writer mutex below closes that race without weakening the
existing digest validation.
The reported review candidates are **not eligible for deletion**.
`deletion_authorized` is always false.

## Single-flight source publication

Committed and dirty publishers now hold an additional writer-only
`.publication.lock` inode in the existing project source directory. The
lock order is shared directory admission, then exclusive nonblocking
writer mutex. This avoids upgrading the outer shared admission that spans
task/delivery metadata persistence. Readers continue using the directory
inode on read-only mounts; maintenance still excludes all admitted readers
and writers with its exclusive directory admission.

The writer mutex is opened without truncation or symlink traversal, with
private permissions, a regular single-link file, the control-plane UID
and the same device as the admitted directory. The name must still resolve
to the held inode after acquisition. Never remove this lock file, even
when a namespace currently contains no bundles. It is an excluded
non-bundle entry in the existing retention inventory.

Contending publishers fail before starting Git bundle creation with
`source_publication_contended`; no automatic retry or fallback build is
started. The next explicit request observes the existing artifact and
reuses its bytes after the existing full private-snapshot semantic and
SHA-256 proof. Different project namespaces remain independent. Dirty
snapshot derivation, trusted remote fallback, invalid artifact handling,
task digest pins and private worker copies retain their previous
contracts. This is cooperative exclusion, not protection from external
writers that ignore or replace the lock.

Qualification uses actual Git fixtures: simultaneous committed and dirty
requests for the same project, a concurrent different-project publish,
repeat publication with unchanged bundle inode/digest/mtime, lock release
after failure, and symlink/FIFO/hardlink/permission refusal. The full
existing retention and digest-binding suites remain required. Drain old
control-plane publishers before accepting the new writer boundary in
production; a mixed-version writer does not participate.

This change prevents duplicate bundle creation/installation among
participating publishers. The private snapshot and full semantic proof on
reuse still consume I/O; no production SSD savings, cross-revision pack
deduplication, or old artifact GC is claimed. A durable reusable proof
with trust/identity and lifetime validation is a separate acceptance gate.

## Remaining GC acceptance gate

Before any destructive retention operation:

- Prove complete pin coverage across task publication, attempts (including
  unknown), archived replay/delivery evidence, dirty snapshots, candidate
  origin references, rollback and recovery contracts.
- Verify participation across all deployed mount aliases and processes,
  including in-flight or old worker scripts, retry/archive pin transfers
  and readers outside the known shared-admission paths. Do not rely on age
  or a one-off filesystem scan.
- Independently prove recoverability from the canonical trusted remote
  without treating Git object reachability as exact bundle digest recovery.
- Bind any proposed action to exact file identity, digest and evidence;
  persist an audited dry-run receipt, then revalidate under the same lock.
- Enforce bounded batch/byte/time limits, and check postconditions, disk
  allocation and reader/publisher races. Preserve all uncertain entries.

No deletion, new runtime service, or new checkout is introduced by this
inventory stage. Production reclaimed bytes remain zero until the full
guarded retention contract is implemented and exercised.
