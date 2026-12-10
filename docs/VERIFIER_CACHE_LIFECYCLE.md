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
The native, offline `test_real_uv_cross_checkout_wheel_reuse` fixture
executes the actual readonly fallback runner for two different checkout
paths with an identical pinned local wheel, using a fixture-only cache.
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
Readonly fallback and other installers retain their existing policy and
require separate qualification. The added scans spend metadata I/O; a
linked legacy environment can require one reinstall and additional private
allocated bytes. Drain older writers before rollout and measure the
actual overhead; never claim this safety migration as reclaimed storage.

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
