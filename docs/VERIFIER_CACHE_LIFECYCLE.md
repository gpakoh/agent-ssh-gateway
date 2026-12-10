# Verifier cache lifecycle (#882)

The SSH executor's verifier root is a private, server-owned, shared volume.
Its environments and tool caches are reproducible, not source or task state.
The incident on 2026-11-27 found 305 GiB of verifier data across 2,974 roots,
including 1,990 older than seven days. The offline operator recovery reclaimed
59.38 GiB; age alone is not a cleanup lease.

## New managed-candidate behavior

Primary, readonly fallback, standalone Ruff and compileall writers derive
one stable project root from the resolved source path. All use its original
.sync.lock inode through the owned child execution; never explicitly unlock
an inherited descriptor or unlink the lock. User-specific fallback venvs
remain isolated under fallback-u<uid>-<user> inside that same project root.
A queued verifier checks the source still exists after locking and before
writing dependency state. New directories use a private umask.

Normal guarded candidate_cleanup retains its Git/registry/delivery checks.
It attempts an exact verifier lease inside the existing lineage and registry
locks. For an exact registered candidate or a bound pending cleanup journal,
the lock marker is established even before the first verification starts.
An observed busy or unavailable lease blocks source removal. After proven
terminal source absence it removes only the recognized .venv and tool-cache
subtrees under that lease. An absent configured verifier base permits no
verifier writers; a late observation is still checked without creating a
marker. Unsafe post-delivery cache observations defer reclamation rather than
authorizing removal. The verifier root, lock inode, source
metadata, unknown trees and canonical project environments are preserved.

The result and success audit include verifier_cache_cleanup with state and
removed_trees. reclaimed means exact generated trees were removed (zero is
idempotent); absent means the configured cache was not present; busy or
deferred_unsafe means reclaiming was not established. Source delivery remains
valid on a cache-only failure. Repeat the same exact terminal cleanup
transaction for a deferred result, not a new candidate. Counts are not
physical freed bytes. No global directory walk or automatic volume prune
is introduced.

## Dependency artifact reuse qualification (#1133)

A shared wheel cache is not equivalent to a shared virtual environment.
The original native, offline `test_real_uv_cross_checkout_wheel_reuse` fixture
executed the actual readonly fallback runner for two different checkout
paths with an identical pinned local wheel, using a fixture-only cache.
After fallback copy admission, the copy arm still runs the production runner;
clone/hardlink arms invoke uv directly only inside disposable test fixtures.
It verifies a cold preparation, warm cache hit without another preparation,
stable cached artifact identity, unchanged source manifests and actual
device/inode identity of both installed files and the cache artifact.
It then modifies only the first fixture installation and checks the other
installation and cache bytes. No production cache is used or modified.

The initial executor qualification (2026-12-10, base 77dc5101,
job dc313b94-8b85-450c-b3a1-80aa27c1cd18) found:

- `copy`: the two installations and cached artifact have separate inodes;
  changing the first installation leaves the second and cache unchanged.
- `hardlink`: all three share an inode; writing the first installation
  changes the second and the cache.
- `clone`: the initial isolation assertion failed (one inode, not three).
  Clone mode can fall back to hardlinks; do not rely on its name as an
  isolation guarantee. The portable probe observes actual identity and
  verifies the resulting write behavior instead of asserting filesystem
  capability from the requested mode.

Only copy mode is qualified here for **installed-file isolation**. This
does not qualify a writable uv cache for different trust domains: check
processes with direct access to the cache can still modify it. No new
production shared cache or link mode is enabled by this test. Existing
environments require separate migration/identity proof before changing
their installation policy. The fixture establishes reuse of a prepared
wheel, not physical block sharing or reclaimed disk bytes; ext4 was
observed at the host development mount, not proven to be the fixture's
filesystem. The initial native verifier itself reported hardlink fallback
to full copy during its real dependency bootstrap.

A production design must use trusted immutable artifacts with a
read-only consumer boundary, distinct writable environments, verified
effective dependency inputs and trust/toolchain identity, and bounded
publication/reclaim admission. Do not select hardlinks (or unqualified
clone mode) to reduce allocation. A safe artifact reuse design must
separately measure cold/warm latency, actual physical allocation and
terminal-cycle retention, including changed dependency inputs and
interrupted/concurrent publication. This fixture is a prerequisite,
not closure of the #1133 storage reduction gate.

## Ten terminal cycles: native fixture observation

The copy-mode cross-checkout fixture additionally creates ten independent
source identities, with two simultaneously present before the first
reclamation. It exercises the real terminal_verifier_lease primitive,
verifies refusal while the fixture source exists, removes only its own
test source, verifies generated venv/bytecode absence, idempotent reclaim,
stable lock inode, unchanged cached wheel bytes and no repeated wheel
preparation. This is the lower-level cleanup primitive, not an end-to-end
Git delivery/registry transaction. It does not touch production storage.

Native executor observation on 2026-12-10, job
526ff5ee-098e-4e53-a989-1e2e14247501 (three link-mode tests passed):
the first two active fixture roots occupied 1,662,976 bytes each; the
remaining eight 1,667,072 bytes each. All ten retained 32,768 bytes per
root after reclaim (327,680 bytes total), including intentionally retained
lock/metadata directories. Summed per-root allocated reduction was
16,334,848 bytes. The one fixture wheel archive retained 425,984 bytes.
Total uv cache allocation increased from 483,328 to 516,096 bytes between
the A/B and final observations: the entire 32,768-byte increase was in
interpreter-v4, not archive-v0 or wheels-v6. The test originally assumed
constant total cache allocation; actual observation disproved that
assumption, so the portable test separately verifies wheel identity and
reports cache categories and per-cycle allocation instead.

Cold elapsed time was 2,135 ms; the nine warm runs ranged from 1,457 to
2,134 ms. These are elapsed fixture invocations, not isolated dependency
install time or a performance guarantee. Measurements use lstat st_blocks
times 512, counting each device/inode once per measured tree and not
following symlinks. They do not measure unique physical extents, host
writes, or a global df delta. The tiny local wheel is not representative
of production dependency graphs. Retained metadata still grows with
checkout identities, so neither total retention stabilization nor the
immutable cross-trust-domain artifact design is qualified by this test.

## Primary runner copy admission

The primary locked Python runner now requests `uv sync --link-mode copy`
explicitly (also in the read-only/no-install-project branch). Under the
existing inherited FD 9 lease it observes the actual generated .venv
before sync and again before clearing the existing .sync-incomplete-v1
journal. A bounded owned-tree scan (at most 200,000 entries per scan)
detects multiply-linked regular files; do not infer isolation from a
previous stamp, filesystem type, or link mode alone.

If a recognized existing venv has such files, the existing interrupted-sync
inode-bound recovery lease removes only that generated tree before uv
installs it again. An already unlinked environment is retained. The scan
does not follow symlinks, and foreign ownership/device, special files,
unrecognized environment, unexpected mounts or a changed identity fail
closed. If a sync still produces a hardlinked regular file, no check
executes and the incomplete journal remains for the next explicitly
requested verification. No extra persistent policy marker, global cache
prune, source deletion or automatic check replay is introduced.

This is protection against regular-file aliasing for cooperating primary
runner invocations, not a proof of artifact authenticity, absence of all
symlink targets, or isolation from arbitrary same-UID processes. It does
not repair an already poisoned uv cache; no trust domains are combined.
Other installers require separate qualification. The added scans spend metadata I/O; a
linked legacy environment can require one reinstall and additional private
allocated bytes. Drain older writers before rollout and measure the
actual overhead; never claim this safety migration as reclaimed storage.

## Readonly fallback copy admission

Readonly fallback now uses the same primary journal primitive with the
original FD 9 project lock and its fixed direct, user-specific fallback
directory. Before accepting a warm stamp, the probe checks owned-tree
regular-file link counts, identity, mounts and the existing journal.
A known generated venv with aliases or a broken interpreter is rebuilt
through the inode-bound journal, not a bare recursive shell removal.
Unrecognized or unsafe environment entries fail closed and remain intact.

All fallback sync and requirements installations explicitly request
`--link-mode copy`, independent of the ambient uv link mode. The same
journal validates the post-sync environment before publishing the stamp;
a failed or interrupted sync cannot authorize reuse. The actual uv fixture
now requests ambient hardlink mode in the production copy arm and introduces
a real legacy cache alias after the A/B observation. A warm invocation
must rebuild that alias before executing, with the original lock, source,
second environment and cache preserved. Deliberately unsafe link modes are
only exercised by direct uv commands in disposable fixtures.

This extends regular-file isolation, not a read-only artifact boundary or
provenance of existing cache bytes. It does not repair previously corrupted
artifacts, eliminate symlink risks or claim protection against arbitrary
same-UID writers. Additional metadata scans and one-time migration costs
must be measured; the existing persistent lock is never removed.

## Rollout and existing history

Before enabling the new lifecycle on the real shared volume, drain prior
verification jobs and restart the relevant Gateway/MCP/SSH executor
components together: old fallback writers used a different lock and must
not overlap the new cleanup. Confirm equal resolved source identities and
private verifier-root ownership across the execution/control planes.
Qualify with an isolated real candidate: perform checks, observe the
environment, complete guarded cleanup, observe source/registry absence,
generated cache absence, stable lock inode and the audit/result receipt.

Historical sibling fallback directories with the old 8-character path hash
and user suffix are not removed by this change. Existing unknown or unsafe
trees, caches for candidates that never complete cleanup, and physical
history from prior releases still require separate bounded reconciliation.
Use the operator-approved offline cleanup with drained consumers for that
backlog; never infer inactivity from directory age alone. Disk-pressure
monitoring remains necessary. This change is not a global TTL janitor.
