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

The source project directory inode is the lock object. No persistent lock
file is created or unlinked. Committed and dirty publishers, the task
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
initial clone completed. Shared admission also does not serialize different
publishers; the existing digest validation is not weakened.
The reported review candidates are **not eligible for deletion**.
`deletion_authorized` is always false.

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
