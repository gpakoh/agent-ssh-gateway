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

Defaults: age threshold 30 days, at most 10,000 directory entries, 64 review
candidates (oldest first), 1 MiB per task record and 32 MiB total metadata.
Counts and allocated bytes describe canonical single-link regular bundle
files only. Other entries are excluded. Incomplete or unsafe task metadata,
missing state directories, and scan-budget exhaustion suppress the entire
review candidate list. No bundle content is read by this stage.

A complete scan means only that the bounded observations completed; it is
not an atomic snapshot. In particular, a task may be published between
observations, a candidate may use a bundle as its origin, an archive may
retain replay evidence, and an external consumer may pin the same bytes.
The reported review candidates are **not eligible for deletion**.
`deletion_authorized` is always false.

## Remaining GC acceptance gate

Before any destructive retention operation:

- Prove complete pin coverage across task publication, attempts (including
  unknown), archived replay/delivery evidence, dirty snapshots, candidate
  origin references, rollback and recovery contracts.
- Coordinate publication, task creation and consumption under a shared
  lifecycle protocol. Do not rely on age or on a one-off filesystem scan.
- Independently prove recoverability from the canonical trusted remote
  without treating Git object reachability as exact bundle digest recovery.
- Bind any proposed action to exact file identity, digest and evidence;
  persist an audited dry-run receipt, then revalidate under the same lock.
- Enforce bounded batch/byte/time limits, and check postconditions, disk
  allocation and reader/publisher races. Preserve all uncertain entries.

No deletion, new runtime service, or new checkout is introduced by this
inventory stage. Production reclaimed bytes remain zero until the full
guarded retention contract is implemented and exercised.
