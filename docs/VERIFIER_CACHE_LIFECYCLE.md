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

## Managed task-state guard (AO-022 historical recovery, #1133)

The old AO-022 archive contained an exhaustive shell-based active-task
status scan and explicit creation-base identity checks. The current
candidate cleanup already has stronger delivery, registry, verifier lease,
local evidence and tombstone checks. Restore the missing managed-state
observation without reintroducing the old shell parser or API signature.

When MCP_AGENT_STATE_ROOT is configured, cleanup checks the exact
candidate's hashed project namespace in that root. The root must be a
readable/searchable absolute directory chain without symlinks. Only a
missing project suffix or tasks directory below that observed root, or
an empty tasks directory, can pass this additional check. Any entry in
tasks blocks, even a claimed terminal task, until the existing task
archival/reconciliation path preserves its evidence. Other projects'
tasks are not scanned. Symlinks, invalid types, inaccessible roots and
observed identity changes block without returning private paths, task
names or contents. The check does not create, archive or delete task state.

This intentionally conservative adaptation does not infer a stopped
worker from agent-status.md or a failed shell ls. It uses no-follow
directory descriptors and two matching empty observations, inspecting
at most the first task entry. Existing local evidence checks remain
unchanged when managed state is unconfigured and also remain required
when configured. The managed observation runs before and after the
existing reference guard at each cleanup boundary, including retries of
completed source tombstones before generated-cache reclamation.

For a modern prepared candidate (metadata v1), also recompute its
project ID from the source project, branch and recorded creation base.
An inconsistent base fails before the registry transaction. Adopted v2
candidates do not claim a known creation base; retain their existing
reconstruction and delivery checks. Cleanup mode remains in the current
audit contract rather than reviving the old mandatory reason argument.

These observations are not an atomic exclusion of task writers. They
supplement, never replace, the existing lineage/registry/verification
locks and reference checks. A task starting after the last observation
is outside this proof; do not infer general writer-lifetime fencing or
safe archival of a still-running job from this guard.

## Completed cache replay after archive-ref retirement (#1133)

A completed candidate cleanup tombstone may still carry an original
archive/candidate-* preserved_ref after the historical branch has been
retired. The source transaction is immutable evidence, not permission
to rewrite its preservation mode or recreate an archive branch.

The public candidate_cleanup adapter now permits a cache-only replay
with the same original parameters when the exact v1 tombstone is
complete, the candidate directory and both registry entries are absent,
and the trusted remote definitively reports that preservation ref absent.
The exact recorded HEAD must be an ancestor of a freshly observed
protected remote default HEAD using the existing canonical source Git
objects, with grafts and replacement refs refused and commit-graph
acceleration disabled. A shallow boundary may hide ancestry but cannot
create a positive path; accept only actual successful merge-base
--is-ancestor, including a shallow checkout where the path is present.
Missing objects or a path cut by a shallow boundary fail closed.
Full history is still required for the separate equivalent-merge
contract. No fetch, branch creation or clone is performed by this proof.
If needed, use the existing exact trusted fetch separately.

The default identity and archive absence are observed again after the
existing reference/audit guard; any drift, restored candidate or registry
entry, or published original delivery branch refuses the replay. The
existing managed-task checks and terminal verifier lease, mount/ownership
checks, pending/outcome journal and generated-tree scope remain required.
The required destructive intent audit binds the alternative exact
default branch and SHA; the result reports retired_preservation. The
original tombstone identity/preserved_ref is not replaced. This cannot
authorize an actual source transaction or infer equivalence from similar
patches, test results, unreachable objects or a deleted ref alone.

The historical OAuth HEAD b5d2bfb8 is an exact default ancestor; three
other missing-preservation records (d9f765bb, fd0c38b1, 98a49448) are not.
Even patch-equivalent replacement is insufficient under this contract.
Legacy verifier key layouts require independent reconciliation.
This proof is an observation under cooperating locks, not a global
remote-Git CAS or detached worker lifetime fence.

## Managed archive terminal observation (#1175, #945)

The historical AO-022 task workspaces retain exact patches and worker
attempt-state records, but their Gateway job results have expired and
no trusted preclaim is present. Their archived status is not a worker
lifetime proof. Keep those existing workspaces, task evidence and
preserved Git ref until a separately reviewed historical retirement
contract supplies the missing lifecycle and content-preservation proof.
The old age-only runtime GC must stay disabled.

For newly archived managed tasks, the public archive_agent_task adapter
uses the existing source-directory admission inode exclusively while it
classifies the exact task directory, records a trusted job observation,
and performs the existing archive rename. The read-only classification
refuses conflicting/unsafe or absent task state. Already archived replay
does not query an expired job or cross the rename boundary.

The trusted task-candidate store's immutable attempt binding must name
the exact accepted job. The authoritative Gateway job-result plane
must return that same job ID, completed with exit 0 or failed with a
factual nonnegative nonzero exit, and valid creation/completion times.
Locally interrupted, ambiguous, cancelled, pending, missing, expired
or unbound jobs do not qualify. No worker-authored status or heartbeat
is sufficient. Persist only the small terminal-observation.json record
using the existing control-plane journal writer (fsync before rename),
bound to project, task, attempt, job and canonical binding digest. Never
copy the full job command, log or source tree. Refuse mismatched existing
receipts; an identical receipt after a failed archive rename can be
reused without replacing its inode, after a fresh authoritative read.
A missing receipt is not repaired from worker-authored evidence.

The observation records a remote command exit, not the lifetime of
arbitrary detached descendants. It explicitly sets
worker_termination_proven=false and deletion_authorized=false. Exclusive
admission protects only participating source/task reservation writers;
it is not a general task writer lock. Legacy unconfigured local
transport retains its old behavior without producing a trusted receipt.
No runtime workspace, archive contents, object, verifier cache or source
bundle is deleted by this feature. A subsequent cleanup contract must
independently bind terminal execution/lifetime evidence, exact preserved
content, remote reachability, task and verifier leases, mount boundaries,
bounded inventory and durable cleanup intent/outcome.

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

## Offline hash-pinned wheelhouse qualification (#1133)

The next artifact boundary is the existing immutable verifier image (or a
separately proven read-only mount), not a new writable shared volume. The
internal verifier_wheelhouse module binds a trusted producer's effective
input digest, resolved requirements, exact wheel index, runtime/base image,
Python ABI/platform/runtime digest, installer digest, selected extras/groups,
trust domain and fixed offline copy policy into a deterministic SHA-256 key.
The base image digest is the image before artifact publication; the final
image digest must be attested separately to avoid a circular build identity.
The key cannot prove that the producer actually observed all effective inputs.

The plan accepts only a fully resolved flat set of exact version pins and
SHA-256 hashes, rejects duplicates, includes, URLs, markers and editable
installs, and passes the exact checked manifest bytes to uv via stdin.
A fresh private venv is created with no-cache, offline and no-config;
installation additionally uses no-index, wheel-only, require-hashes and
copy. There is no shared mutable venv or persistent interpreter cache.
The trusted caller still has to establish a read-only artifact boundary,
private scratch and a sanitized environment. This is an internal
qualification primitive, not an enabled production consumer or publisher.

Initial native executor qualification on 2026-12-10, job
d09dbac1-e591-4b51-a7af-920084632196, used two local fixture wheels including
one transitive dependency, an exact hash-pinned manifest and ten fresh
venvs. Every installed payload had a separate regular-file inode; writing
one venv left the wheelhouse and the other live venv unchanged. The
wheelhouse occupied 671,744 allocated bytes, the deliberately empty
persistent cache directory stayed at 4,096 bytes (zero new entries), and
transient scratch was empty after normal exit. Install elapsed times
ranged from 522 to 1,018 ms. Missing a transitive pin or replacing a wheel
with a different valid ZIP under the same name/version was refused.
These timings are for venv creation plus wheel installation, not the
whole verifier invocation, and cannot be compared directly to earlier
runner elapsed times. This fixture uses test-owned directories and
does not simulate a kernel-enforced read-only boundary.

The follow-up native execution of the identity-bound stdin plan (job
483e46fc-62f0-4148-acdb-e753ad31023a) passed all 31 contract and native
scenarios. Ten installs retained the exact same allocation and refusal
results; installation elapsed 230–273 ms in this observation. Key changes
for trust, dependency inputs, requirements, wheel index, runtime, base
image, installer and selected groups/extras were tested independently.
The fixture uses a synthetic base-image identity; it is not an OCI
attestation or a controlled performance comparison.

The staging index is now derived from actual observed wheel files rather
than an arbitrary caller-provided digest. Keep the approved requirements
manifest outside the flat wheel directory. The index is SHA-256 over
canonical JSON (schema wheel-index-v1; sorted filename, size, SHA-256
records). Every wheel must match an exact normalized package name,
textual pinned version and one approved hash; each pinned package must
have at least one wheel. Extra entries, symlinks, multiply-linked files,
special files, foreign-device files, missing pins and observed identity
changes fail closed. No more than 8,192 wheels or 2 GiB of wheel content
are read in one observation, using no-follow directory descriptors and
bounded streaming reads. The install plan independently recomputes the
index before issuing either uv command. A changed filename or tag also
changes the index even if the bytes match. Exact textual version matching
is deliberately conservative; semantic version normalization and
platform/ABI compatibility must be established by the trusted producer.

Native observation on 2026-12-10, job
9e0be8aa-2c73-4af4-87c7-7cfd252a9521: 44 contract and real uv tests
passed, ten private installations, 667,648 allocated wheel-directory
bytes (manifest now outside that directory), empty persistent cache
unchanged at 4,096 bytes, install elapsed 263–374 ms including index
preflight. Missing transitive pin and altered valid wheel refused before
creation; actual uv also rejected a wheel altered after preflight.
These are tiny fixture observations, not a production performance
or disk-reduction estimate.

The index is not an atomic snapshot, ZIP validator, lock resolver, proof
of dependency closure or proof of artifact authenticity. Quiesce staging
writers and attest the immutable artifact before consumption. Rehashing
large wheelhouses adds I/O; no production consumer is enabled, and a
real immutable boundary may permit a separately qualified admission
cache. Never treat a successful observation as a lifetime write fence.

## Locked wheel selection and staging producer

The producer consumes exact bytes from a trusted `uv export --locked`
of an attested dependency input graph and the SHA-256-bound uv.lock
(version 1, revision 3). The native qualification uses
`--offline --no-cache --no-config --no-emit-project --no-header
--no-annotate --all-extras --format requirements-txt`. The caller must
attest the actual uv execution, project/lock/configuration and chosen
extras/groups, and use the locked producer toolchain (including packaging).
The helper evaluates exported PEP 508 markers on the current producer
runtime, rejects unresolved extra/group selection and non-registry
packages, and intersects exported hashes with exact locked wheel hashes
(excludes sdists). It does not independently prove that arbitrary export
bytes contain the complete graph.

For the initial PyPI-only contract, selection uses packaging's runtime
wheel tags, one deterministic best compatible wheel per selected pin,
and the exact lock filename, SHA-256 and length. Only the existing
pypi.org/simple registry and HTTPS files.pythonhosted.org/packages/
origin are accepted. No re-resolution, sdist build, generic caller URL
or cross-platform cache sharing is introduced. Producer and consumer
must have attested compatible runtime/toolchain identities. The
conservative textual version restriction still applies.

The internal staging context streams each selected wheel from a trusted
producer transport into a fresh private scratch directory, verifies exact
length and SHA-256, then computes the observed wheel index. No incomplete
directory is yielded. Normal exit or exceptions remove only the
context-owned scratch tree. The transport must impose a deadline and
verify the origin; there is no production downloader or publication
endpoint yet. Process-death scratch recovery, single-flight immutable
image publication, final image digest attestation and actual read-only
consumer integration remain distinct gates. Never treat scratch mode
bits or the observed index as an immutable security boundary.

Native qualification on 2026-12-10, job
6a7c141a-4483-40a6-b8b6-72478db7df80: 63 contract/native tests passed.
Actual locked export of the Gateway project on Python 3.12.16 selected
117 dependencies (excluding the editable project) with unchanged lock
and pyproject. The compatible wheel plan contains 117 exact wheels,
83,576,838 bytes of declared locked payload and 11,365 manifest bytes
(previous multi-platform export manifest: 177,107 bytes). This is
metadata selection, not an actual download or physical storage estimate.
An independently staged valid local fixture wheel was installed and
imported by actual offline uv, then the staging directory was removed.
Short/long/corrupt payload, interrupted transport/publication and
non-private scratch refusals were exercised. The existing ten-install
fixture retained an empty persistent cache at 4,096 bytes.

Remaining gates: attest complete effective input and actual toolchain
observations, implement the approved acquisition transport and immutable
OCI publication/admission, qualify actual runtime/trust and consumer
integration with a production dependency graph. Editable project
installation remains a separate operation. No automatic fallback from a corrupted matched
artifact to an unverified online install. Qualify real isolated container
consumption, concurrent publication and restart, production dependency
graphs, and full registered-candidate terminal cycles before enabling
reuse in production. No global cache deletion or physical savings claim.

## Actual Gateway graph acquisition and offline qualification

The producer now snapshots the two supported exact inputs (pyproject.toml
and uv.lock) into private scratch and invokes the trusted uv binary itself
with the fixed offline, locked, no-config export. It does not accept a
caller-supplied export as evidence of the selected graph. This initial
contract excludes uv.toml, tool.uv, dependency groups, workspaces, source
overrides and dynamic project metadata. The input source must be a trusted
producer checkout, not a candidate. The two-file digest describes this
narrow export contract, not arbitrary build-time dependencies.

The fixed acquisition transport accepts only the HTTPS PyPI file origin
and exact lock URL, verifies TLS, forbids redirects and encoded responses,
checks the declared length, and delegates actual byte length and digest
verification to the existing staging operation. A socket timeout is not
a whole-publication deadline: the supervising job must impose its own
total deadline. There is no automatic retry or persistent staging cache.

Actual native qualification, job 13feb476-ec55-4553-8b73-bc644402ae2c
(2026-12-10, Alpine 3.22.7, Python 3.12.16, uv 0.12.5 musl):

- 117 actual locked wheels, 83,576,838 payload bytes,
  83,816,448 allocated bytes across the wheel files.
- Observed wheel index SHA-256:
  7f24fbf24f9db93f3a2e5b87f0a96b1d2cf2ac802e246f6a5a9e9e2cfe210a1d.
- Initial HTTPS staging took 1,487,585 ms. Two fresh offline installations,
  exact installed distribution-set comparison, uv pip check and actual
  pytest/Ruff/Mypy version probes took 6,027 and 5,581 ms respectively.
  The persistent uv cache directory was absent. All fixture scratch
  was removed on normal completion, with original inputs unchanged.
- The full qualification uses a synthetic base-image identity; the
  interpreter executable hash is not an attestation of the entire runtime.
  It does not prove a kernel-enforced read-only artifact boundary,
  editable-project install equivalence, or normal production check
  execution. No new production artifact was retained.

This network-dependent qualification is explicitly selected by the full
pytest node ID, not run as an automatic host-smoke download or a routine
unit check. The observed cold acquisition time is unsuitable for repeated
per-release downloads. The next integrated image path must reuse one
immutable artifact by effective-input and toolchain identity, qualify
publication/consumption and measure actual allocation under the existing
Docker/SSH boundary before enabling it. Do not add a per-candidate
wheelhouse, shared writable venv or additional persistent cache.

## Separate immutable wheelhouse image qualification

The new qualification image derives from an exact, previously admitted
SSHD OCI digest (fixed internal repository). It is not the production
SSHD image. Its Dockerfile-specific allowlist sends only pyproject,
uv.lock and four producer/lifecycle modules, not the checkout or agent
volumes. The builder bootstraps the pure-Python packaging module directly
from its exact hash-verified lock wheel, then selects the full graph on
the actual base runtime. The bootstrap bytes are reused by the producer,
not downloaded twice. At most eight wheel acquisitions run concurrently;
queued work is cancelled and running writers are joined before cleanup
on an error. The owning build has a 30-minute acquisition deadline.

The builder publishes once in a root-owned image directory by moving the
already verified wheel directory (same filesystem) and atomically renaming
the sealed receipt/manifest/wheel tree within a private trusted build
parent. No additional producer venv, persistent staging cache or copied
wheel set is retained. The receipt binds effective inputs, the exact
lock, selected manifest and index, base OCI digest, observed Python
executable/version/ABI/platform, uv executable and dev extra. The Python
observation is deliberately narrower than complete runtime attestation;
the base and independently observed final image identities are required.

The separate Verifier wheelhouse qualification workflow is limited to
relevant PR changes or explicit dispatch. It does not run on routine
release pushes, use a registry credential in a PR, push a tag, deploy,
or mount production state. It requires the exact base image already
present on the approved runner. A different/missing base fails rather
than pulling an unqualified mutable tag. It builds one image, records
its exact local image ID and runs it as mcpuser, with network disabled,
kernel read-only rootfs and bounded disposable tmpfs. The consumer checks
the actual filesystem read-only flag, root-owned immutable file metadata,
the receipt, full wheel index and runtime observations. Two fresh offline
copy-mode installs must have identical exact distribution sets, uv pip
check and real pytest/mypy outcomes using the project's config. Positive
and negative checks, artifact payload/allocation, temporary environment
allocation and absence of persistent uv cache are logged separately.
A local image ID is not a registry-published OCI digest.

This is a distinct image qualification gate, not the production consumer.
The first approved base is the SSHD digest released by CI 31433;
a manual dispatch can select a different already-admitted exact digest.
A full graph build must pass this workflow before any runtime consumer
is considered. No editable-project installation, application test-suite
equivalence, cross-project reuse, registry promotion, shared writable
venv, or automatic fallback on corrupted artifacts is enabled. The
eventual production route must bind the trusted final registry digest,
same effective graph and compatible runtime, and preserve the separate
editable-project build/install semantics. Do not retain one artifact
per candidate or per release: artifact reuse and retention must be
keyed by stable effective graph and runtime, not release timestamps.

## Separate editable-project qualification

The runtime lock does not include setuptools even though the exact
Gateway metadata requests `setuptools>=68.0` with
`setuptools.build_meta`. The qualification image therefore adds a
separate build-only wheel, pinned to setuptools 84.2.1 and the PyPI
wheel SHA-256 in docker/verifier-wheelhouse/build-requirements.txt
(https://pypi.org/project/setuptools/84.2.1/#files). This is an explicit
qualification policy choice, not a package from uv.lock or a claim that
every other build environment resolves the same setuptools version.
The trusted image acquisition uses hash-required, no-deps, wheel-only
pip download; the consumer revalidates the separate read-only
requirements and wheel index. Its editable key binds the original
runtime graph key, backend manifest and backend wheel index.

The exact checkout's tracked pyproject, uv.lock, README, app tree and
two existing project test modules are streamed by git archive into
fresh private tmpfs in a second nonroot, network-disabled, read-only
container of the same observed image. Only the bounded allowed
regular-file/directory subset is accepted; traversal, aliases,
nonregular members, duplicate entries and missing required files fail.
No source checkout is baked into the wheelhouse image or persisted.
The helper admits the exact graph and supported static build-system
before creating a private environment. It installs the 117 locked
runtime packages offline, then uses uv pip install --editable with
build isolation and --no-deps, --no-index, --offline, --no-cache and
only the separate verified build-wheel directory. The installed
distribution set must change by exactly the one local project.
Setuptools stays out of the runtime environment. PEP 610 editable
metadata and an isolated import from an unrelated cwd must point
at the temporary source tree. No setup.py/setup.cfg/uv.toml override
or preexisting project venv is admitted.

The qualification runs the real repository's build-info and
circuit-breaker pytest tests and mypy on their actual application
modules, using uv run --frozen --extra dev --no-sync with the private
environment and original project config. The tracked source bytes
must remain unchanged, no permanent uv cache or in-source venv may
exist, and the temp environment is removed. Generated setuptools
metadata inside the disposable source is allowed. The qualification now also exercises the existing primary verifier's
no-install-project case. In the same private archived source, first
remove write permission on the source tree, install only the exact
runtime graph in a fresh disposable environment, and run the actual
pytest and mypy targets with all extras and no sync. No editable backend
artifact is accessed by this branch. Check that the project distribution
is absent, source files and permissions remain unchanged, and no
persistent uv cache or in-source venv was created. Restore only the
private archived tree's original modes and remove that environment
before the separate editable check. The archived tests include their
package initializer so imports exercise the real checkout semantics.
This permission-mode test is not a kernel-enforced read-only source
mount; the image artifact mount remains kernel read-only. The final
workflow PASS requires both source modes and the earlier full-graph
checks. This is still qualification, not an enabled production
dispatch path, a full application test-suite parity proof, a trusted
registry promotion, or a claim of actual production storage savings.
A production dispatcher must independently bind the immutable final
image/graph and preserve these exact check semantics.

## Opt-in candidate delivery bootstrap

The existing isolated Docker verifier can now select this image-owned
bootstrap before its normal locked dev sync. This is the delivery verifier
used for required checks on candidate commits, not the primary SSH
run_tests/run_mypy path. Admission requires an operator-configured immutable
image reference (full OCI digest or exact local image ID), the fixed
image-owned helper, and a narrow list of direct pytest/mypy/Ruff commands or
the existing simple uv run --extra dev spelling. Mutable references, other
extras, arbitrary commands and compound shell checks retain the old path.
The helper independently checks read-only rootfs and exact baked dependency
inputs, refuses source/configuration/interpreter overrides, and invokes
the already qualified editable installer into the existing disposable
checkout's .venv (no additional clone). The artifact receipt does not
authorize selecting its own image. A graph non-match before installation
returns 3; an artifact or installation failure is terminal (90), and the
script emits the fixed wheelhouse bootstrap failure stage, never falling
back to online sync. An ordinary image without the helper/artifact keeps
the existing verifier behavior.

After successful offline bootstrap, only the admitted check batch receives
UV_NO_SYNC/UV_OFFLINE/UV_NO_CACHE/UV_NO_CONFIG and no interpreter downloads;
the original check strings and normal per-check receipt frames are retained.
The new qualification exercises the same fixed isolated Python launcher,
the actual uv run --extra dev command spelling and the dependency graph
before/after checks in the existing disposable image run. No producer
layers or acquisition inputs are changed. This does not publish an image
or enable the option in production; an independently approved immutable
final registry digest and real delivery smoke are still required.

PR #1181's first image CI (#31514) reproduced an image metadata denial
before offline installation: read-only host stat of the exact observed
image's baked inputs showed both pyproject.toml and uv.lock owned by
root with mode 0606, with bytes matching the candidate. The consumer
correctly rejects group/other-writable metadata even on the read-only
mount. Normalize only unsafe input mode bits in a late build layer
after both expensive wheel acquisition stages; do not rebuild or
relax the producer/consumer trust contract. The launcher reports a
closed stage/reason vocabulary on stderr, never raw exception text.
The fixed image passed CI #31517 on the exact candidate (both modes,
actual isolated launcher, six cached acquisition steps). The full unit
matrix separately caught a repeated internal registry literal in the
launcher. The same late layer now writes the actual SSHD_BASE build
argument as a root-owned read-only base-reference file. The consumer
validates its size, type, ancestry, mount and exact base digest against
the artifact receipt; the receipt cannot invent its own base reference.
The runtime Python code needs no duplicate registry address, and the
public-hygiene guard remains unchanged. The new image must qualify again.

## Image-pinned lint-only fast path

The primary SSH `run_ruff` path may now reuse the already installed,
hash-pinned Ruff in the executor image instead of creating or syncing an
application virtual environment solely for lint. The image retains its
hash-pinned wheel requirement and the installed binary SHA-256 in a
root-owned receipt; the fixed root-owned admission helper verifies the
receipt, binary bytes and version. Under the original project lock, it
reads bounded no-follow dependency inputs, admits only the supported
single-project PyPI-only uv lock (no local/VCS/direct URL packages,
dependency groups, dynamic metadata, uv configuration or non-admitted
environment overrides), checks the exact Ruff package version and both
approved wheel hashes, and performs a real offline locked export from
private copies of the inputs. Exactly one unconditional selected Ruff
pin must include the approved image hashes. A final source-input
observation must match the initial snapshot.

A graph non-match or old image without the helper keeps the existing
project sync path. A corrupt trusted artifact or timed-out admission
does not authorize an online retry. A dispatched lint runs exactly once
with the same targets, source working directory and per-project cache,
and emits `VERIFIER_LOCKED_IMAGE_TOOL: ruff` (lint only, no project sync).
The persistent lock remains held until the owned execution completes.
No existing .venv is removed by lint. This is a lint result, not a
successful application dependency installation or CI equivalence proof.

The image build verifies the receipt and actual version independently as
mcpuser, with explicitly provisioned receipt directory modes. Artifact
failures expose fixed role/predicate diagnostics, never raw subprocess
output or caller paths. The pre-push smoke repeats receipt verification
and reports metadata of the fixed public image files before graph admission.
CI 31427 rejected the original implementation at the immutable image
admission gate; native mock-authority tests did not reproduce that error.
This follow-up preserves every trust predicate and adds earlier qualification;
only a green exact-image smoke proves the production boundary.

The pre-push SSHD smoke transfers only the exact root pyproject/lock by
stdin into disposable tmpfs on the exact built image, with networking
disabled, non-root user and read-only image root. It tests positive
admission, actual lint, absent venv/cache, unchanged inputs and rejection
of a local uv configuration. Native tests exercise two distinct cold
source identities, positive/negative Ruff outcomes, stale or incompatible
locks and tampered artifact receipts. No new persistent shared cache,
writable shared venv, generic dependency shortcut or new clone.
The full pytest/mypy dependency artifact and editable-project contract
remain separate P0 gates.

## CI dependency runtime: glibc first-ABI qualification (#1189 / Infra #956)

Native CI 31606 (head 5a74013c) logged 118 installed packages and the
hardlink-to-full-copy fallback in 16 distinct jobs (12 unit shards, two
Checks, Fleet PostgreSQL, E2E): at least 1,888 package installations.
Coverage jobs were not counted; install counts do not measure unique disk
blocks or physical writes. The Alpine/musl verifier artifact is not an
admitted glibc runtime.

The first glibc qualification uses the exact local image ID observed in
both runner pools, not a mutable tag or a claimed registry digest:
`sha256:e4927b147f6fcdbb5f4ccb673c72403370c41192871cf626c0692ba8090106f7`.
The separate path-filtered workflow
`.github/workflows/ci-dependency-runtime-qualification.yml` requires this
image to be present already. It does not build, pull or tag an image,
mount a Docker socket or host directory into the qualification container,
or modify the primary CI workflow or required contexts. The container
has read-only rootfs, bounded tmpfs, memory/CPU/PID and process limits,
and no-new-privileges. The producer uses the existing UV 0.13.7 and
glibc CPython 3.11.18 to install exactly one dependency-only runtime from
the locked manifest and dev extra, with no project install, no build
from sdist, no user configuration and no persistent cache. The first
native run exposed group/other writable modes in the freshly installed
runtime. Before any consumer starts, a bounded producer-only preflight
checks every entry's ownership/device/type and single-link regular files,
then removes only group/other write bits. Links are never chmod'ed; the
subsequent full snapshot still rejects unsafe link destinations and modes.
The second native run exposed a rejected external link. The only allowed
external links are named Python entrypoints resolving to the exact running
base interpreter, independently checked as an owner-matched regular file
on the same read-only filesystem as the container root. A wrong or unknown
target remains a refusal. Native run 31618 and read-only inspection of the
exact base image exposed mode 0717 on the root-owned CPython binary at
`/opt/uv-python/cpython-3.11.18-linux-x86_64-gnu/bin/python3.11`.
The root filesystem and interpreter filesystem must both be read-only;
consumer attempts to create a fresh entry in the interpreter directory
must fail. Native run 31622 reached the first consumer but opening its
running executable returned ETXTBSY, which can occur even on writable
filesystems. The replacement probe checks ST_RDONLY again from the
consumer and accepts only write-denial errors, not ETXTBSY. The
mode exception is restricted to that exact base interpreter, never to
files in the writable tmpfs dependency tree.

Two separately owned source directories receive a bounded Git archive
of actual application and selected tests. Distinct source identity
markers and module paths demonstrate that each consumer imports its own
source while pytest comes from the same dependency runtime. Each runs
the actual build-info and circuit-breaker tests directly through the
runtime interpreter, without uv sync or another venv. Distinct consumer UIDs
cannot write runtime files or create entries, the second is refused writes
to the first source, and each has private HOME/tmp/coverage,
and does not inherit the acquisition proxy environment. The producer
compares a bounded digest/inode/mode/ownership inventory of the entire
runtime before and after each consumer. The source archive rejects
unknown entries, escapes, duplicates and links. The runtime rejects
foreign ownership/device, external hardlinks, unsafe links, special entries
and group/other writable paths. All temporary data is scoped to the
container tmpfs lifecycle; no persistent shared writable cache is created.

This is a **qualification**, not an admission or production runtime.
The producer and consumers share one ephemeral network namespace during
the experiment (dependency acquisition requires network access). Root
ownership prevents consumer writes, but the runtime itself is on a writable
tmpfs, not a physically read-only mount. A real immutable dependency layer
must independently bind the exact base image, ABI/platform, interpreter,
uv toolchain, effective graph, build recipe and trust domain. Consumers
must execute in an independently enforced read-only mount and separate
network/credential boundary. Full CI and project metadata/entrypoint
equivalence, Python 3.12, cross-job layer reuse, immutable publication,
recovery, and measured cold/warm allocated bytes and block-write deltas
remain acceptance gates. A successful fixture does not establish that
CI already avoids reinstalling packages. Do not weaken existing CI or
substitute a shared writable venv based on this evidence.

## Independent read-only CI consumers (second qualification stage)

The first stage was accepted in PR #1191, native run 31624: one install,
two consumers, 28 tests each, 7,583 runtime entries and 263,372,800
allocated tmpfs bytes. That result remains a same-container permission
proof. The native qualifier now exercises the stronger separate-container
boundary; the no-argument script mode preserves the first experiment.

The producer creates one dependency-only runtime in an initially empty
job-unique local Docker volume at a fixed absolute location. It emits
a single receipt binding exact base, Python/libc/SOABI, uv, lock and
manifest bytes, install mode and full runtime snapshot. There is no
project installation in the volume. Two sequential, independently created
containers mount the exact same volume read-only, with read-only rootfs,
network none, cleared proxy configuration, private source tmpfs and
distinct unprivileged UIDs. Each verifies the mount and loopback-only
network, exact receipt before executing source, a root fresh-entry probe requiring EROFS, denied writes from its own
unprivileged UID, and an unchanged full runtime after the real test subset.
An unexpected nested mount, wrong mode/device, changed graph/receipt,
unexpected volume entry or non-isolated network fails closed. No mutable
dependency volume is exposed to either consumer.

The job checks an exact local image, no new image or registry push, no
host directory mount or Docker socket in any fixture container. A single
fresh labelled local volume is created via existing native CI; normal
exit and soft cancellation clean only the job's exact container ID and
its matching volume name/driver/owner label, without force or prune.
The volume is an ephemeral disk-backed artifact, not a tmpfs and not
a published immutable image. Entry/byte budgets are validated after the
locked install; these are not a hard filesystem quota during acquisition.
Hard runner loss can leave the labelled volume behind; it must enter
the existing Infra ownership/reaper process, not generic deletion.

This stage qualifies cross-container reuse with a read-only mount and
network isolation, not immutable image publication, concurrent production
admission, or full project packaging equivalence. There is no persistent
cache or production switch. The remaining gates are a reviewed
content-addressed immutable dependency layer, source-independent
project metadata/entrypoint semantics, CPython 3.12 pinned acquisition
once, full suite equivalence, hard-cancel recovery, and comparable
cold/warm physical I/O measurement. The observed CI31625 baseline
includes eight repeated CPython 3.12.16 downloads (32.9 MiB each);
the existing exact base contains only 3.11, so 3.12 is not silently
substituted with the Alpine artifact.

## Private editable metadata over shared dependencies (third qualification stage)

The accepted stage-two run 31627 demonstrated one dependency install and
two offline read-only consumers. It intentionally omitted the local project.
The complete CI31628 baseline is 18 independent installs of 118 packages
(2,106 dependency installs plus 18 editable installs), including ten
CPython3.12 downloads. The local project metadata is material:
`app.version.get_package_version()` reads installed package metadata.

The editable qualification extends the same ephemeral volume and separate
offline consumer contract. The producer obtains one universal
setuptools84.2.1 wheel with the exact existing verifier editable backend
SHA-256 pin, using pip hash enforcement. A bounded ownership, mode and
single-link check and independent hash validation precede use, and the
wheel digest is included in the graph/runtime receipt. The source must
match the existing static setuptools.build_meta contract, with no build
overrides, dynamic metadata or unqualified project entrypoints.

Each consumer creates its own no-seed venv in private tmpfs; uv performs
an actual offline no-deps editable install with only the pinned local
backend wheel. The shared dependency directory is added via one path-only
.pth in that private environment, never by copying the dependency tree
or manufacturing package metadata. Native run 31634 correctly refused
unprocessed shared .pth hooks. Read-only inspection of the existing verifier
identified uv's _virtualenv.pth plus _virtualenv.py, and a1_coverage.pth.
Only these exact SHA-256-pinned small startup files can be recreated in
private site-packages, after verifying their content and type; the shared
path-only .pth is processed before the coverage hook. Unknown, changed,
unpaired or linked hooks fail closed. No general shared .pth execution is
permitted. Full coverage subprocess equivalence remains a separate gate.
Native run 31636 confirmed the pinned shared hooks, then refused the
root orchestrator's chdir into a consumer-owned mode-0700 HOME before
UID drop. Launch from the unrelated root-owned traversable scratch parent;
keep HOME private and do not add DAC_OVERRIDE or relax its permissions. An isolated
interpreter launched from an unrelated cwd must observe exactly the
shared normalized distribution set plus the local project, no duplicate
names, correct direct_url.json, source marker and package-version API,
and pytest imported from the shared runtime. Tests run via the private
interpreter. The complete shared snapshot and backend hash must still
match after each consumer. Private venv allocated bytes are separately
measured with an 8 MiB/2,000-entry postcondition, not an acquisition quota.

This is still an experimental glibc 3.11 qualification; private metadata
does not by itself establish equivalence of all CLI wrappers, uv run,
coverage shards or full CI. The volume is disposable and not an admitted
persistent layer. The accepted dependency-only mode remains available.
Python 3.12 interpreter acquisition, full CI semantics, immutable
publication, hard-runner-loss recovery, and comparable physical writes
remain separate gates. The main CI workflow is unchanged.

## Canonical CI command qualification (fourth stage)

PR #1193 accepted private editable metadata (native31638: 88 KiB per
private venv, one project install per consumer, shared dependencies
unchanged). That experiment used the private interpreter directly.
Actual locked verifier console scripts for pytest, coverage, mypy and
pip-audit embed an absolute environment interpreter. Placing the shared
bin directory on PATH would select the wrong interpreter. Ruff is a
native ELF executable, not an ordinary Python console script.

The command qualifier validates the four exact console entrypoint
metadata values, then creates small private wrappers with the private
interpreter and a prefix assertion. It links only the verified regular
root-owned, executable, read-only shared Ruff ELF; no shared bin fallback
and no binary copy. The private command environment sets
UV_PROJECT_ENVIRONMENT, VIRTUAL_ENV, UV_NO_SYNC, UV_FROZEN, UV_OFFLINE
and disables Python downloads. These settings are exercised by real uv
commands, not only tested as strings. Each consumer verifies the exact
distribution graph and private interpreter before and after the commands.

The existing Makefile is included in the bounded Git archive. The
qualification runs its canonical test-unit recipe on the two tracked
test files, with the existing CI shard coverage floor override of zero
and an exact 28-test JUnit result. A separate actual subprocess starts
coverage via the pinned startup hook, then the private coverage command
combines that data with the unit data and must report 100 percent for
the small source identity marker. Ruff and mypy check the selected
files; pip-audit --version tests the launcher only (no network audit).
This is a bounded command-semantics proof, not a full suite or overall
69 percent coverage proof. The previous editable-only mode remains
available; the primary CI workflow and its required contexts stay
unchanged. Full source/CLI scope, Python3.12, immutable publication,
hard cancellation and comparable physical writes remain gates.

## Native CPython 3.12 catalog discovery (fifth stage)

Before acquiring an interpreter, the explicit workflow-dispatch-only
`python312_catalog_only` mode observes the built-in catalog of the exact
native uv 0.13.7 in the already qualified base. The host uv 0.12.0 does
not have the required CPython 3.12.16 catalog entry. Discovery uses a
network-none, read-only container and a bounded disposable tmpfs, no
volume or interpreter installation. It validates one exact default
CPython 3.12.16 Linux x86_64 glibc entry and an official Astral HTTPS
archive URL. Unknown versions, identities, mirrors, duplicate entries
or mismatched build dates fail closed. Normal PR runs cannot select
this mode. The URL observation is not an archive checksum, and does
not authorize download or runtime admission. Independently confirm the
published checksum and pin it before the next acquisition experiment.

The native catalog run 31649 observed the exact Astral release build
`20261026` and archive `cpython-3.12.16+20261026-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz`.
The independently trusted archive checksum is still a blocking prerequisite.
A separate pure local extraction helper now requires a reviewed SHA-256,
opens one regular single-link owned file without following symlinks, hashes
before extraction and checks file identity again at completion. It accepts
only a fresh private destination and the `python/` hierarchy, bounds the
compressed file to 64 MiB, total decompressed tar to 320 MiB, regular-file
payload to 256 MiB and entries (including implicit directories) to 20,000. Unknown/special/sparse
or hardlinked entries, unsafe permissions, duplicate paths, non-directory
ancestors, escaping/unresolved symlinks and invalid trailing gzip/tar data
fail closed. Links are created only after regular files; modes are sealed
on the fresh tree and a full content/inode snapshot is returned. A failed
extraction retains at most a bounded disposable partial tree; it is not an
admission receipt. No interpreter is executed by this helper. The fixtures
are not upstream archive bytes, so actual archive layout and budgets must
still pass native qualification. No download or producer/consumer switch
is wired until the independent pin and ABI contract are verified.

The receipt schema now binds an explicit target ABI, not the version of
Python running the orchestrator. The accepted base profile is CPython
3.11.18/x86_64/glibc 2.35/cpython-311-x86_64-linux-gnu; the intended
managed profile is CPython 3.12.16 on the same host ABI with the 312 SOABI.
The base launcher verifies its actual ABI. A managed receipt requires an
exact observed ABI, independently reviewed archive SHA-256, and bounded
full interpreter-tree identity separately from the dependency snapshot.
Missing, mismatching or cross-profile evidence is refused. The producer
and private venv creation take an explicit interpreter, and the shared
site path is selected by the exact target version. These are preparation
contracts only: the native workflow still executes the existing 3.11
path. No managed interpreter execution, mount admission or acquisition
is wired until the upstream pin is established and actual qualification
passes. Synthetic receipt tests do not attest the upstream tree.

The explicit dispatch-only `python312_checksum_only` experiment uses
an offline local file mirror with a tiny gzip tar containing a single
non-executable text marker. It retains the native uv built-in catalog,
requires a rejected install and an explicit expected/actual checksum
mismatch, compares the actual checksum with the locally computed fixture
hash, and checks for absence of installed interpreter data. A third-party
lock record is corroboration only, never the trusted pin by itself.
The isolated container has a read-only rootfs, no network, no capabilities,
no executable tmpfs and no persistent volume. A missing or ambiguous
native diagnostic fails closed. This can establish the expected hash from
the pinned native base catalog, not a publisher signature or verification
of the actual upstream archive. No real interpreter is downloaded here.

Native checksum qualification 31654 succeeded and was independently
accepted by Infra #956 event 77411. The exact catalog expected SHA-256
is `ce4f6d0a6cfdb3bed6e44c2f9affd85943c76a42e25ad3a259002f31d6fb8a20`.
The dispatch-only `python312_interpreter_only` mode now streams that
fixed HTTPS archive via the existing approved CI network, restricts
redirect hosts to known release infrastructure, bounds compressed bytes,
checks SHA-256 before extraction and applies the bounded archive parser.
The producer observes the entire interpreter tree and exact ABI under an
unprivileged UID. Two fresh network-none containers mount the same labeled
disposable volume read-only and independently validate the producer receipt
before executing the interpreter, check root EROFS and actual stdlib/ABI,
create a private no-seed venv, and verify the full tree is unchanged.
The exact existing cleanup contract removes the temporary volume. This mode
qualifies the interpreter alone, not the managed dependency graph or full
CI command equivalence. Native 31655 downloaded and hash-verified the
real 34,505,639-byte archive and passed the producer ABI probe, but the
post-probe aggregate snapshot comparison failed. The interpreter receipt
now separates bounded allocated-block accounting from stable identity
(content, inode, mode, owner, logical bytes and entry count). Every
before/after difference is logged; any stable identity change still fails.
This avoids treating writeback allocation as a content change, without
claiming the cause of the initial mismatch before observing it in CI.
The ordinary PR path remains the accepted glibc311
qualification. No permanent image or runtime admission is implied.

The dispatch-only `python312_dependencies` experiment builds the full
managed interpreter and locked dependency runtime in the same ephemeral
volume, with exactly one pinned archive acquisition and one dependency
sync. Runtime symlinks may resolve only to the exact separately verified
managed interpreter within that volume; the legacy base-rootfs exception
is not extended. A combined receipt binds both stable tree identities,
lock, manifest, ABI, uv/base, and the verified backend wheel. The consumers
verify that receipt before executing either interpreter or dependency code,
then run the actual ABI/no-seed venv smoke, private editable installation,
canonical bounded Makefile test-unit, coverage child/combine/report,
Ruff/mypy and pip-audit launcher check. Both full trees and backend are
verified again. Allocated-block measurements remain bounded and reported,
not used as identity for this managed mode. Normal PR runs retain the
existing glibc311 path until managed qualification succeeds; no persistent
artifact or primary workflow switch is implied.

## Historical completed-tombstone review queue

In the admin/repo-scoped write-mode MCP catalog, the read-only
`candidate_verifier_retention_inventory(source_project, max_rows=50,
after_project_id=None)` joins modern existing verifier keys to the exact
current cleanup tombstones. It uses server-controlled workspace, journal
and verifier roots. The bounded scan checks source identity, registry and
physical absence, the stable verifier name, an existing lock inode, known
generated root entries, and a complete matching journal. It does not open
remote Git or Gitea, take a writer lease, create a marker, change a journal
or remove anything. The queue is non-atomic and capped at 100 rows per
page, with a lexicographic project ID cursor and 10,000-root scan budget.
Incomplete scans withhold the queue. Counts and pagination are observations,
not proof of eligible bytes or an exhaustive historical delivery record.
Legacy names, missing or unsafe journals, abandoned/equivalent-merge
transactions and unknown roots are excluded from the retry queue.

Each review row is a candidate for the existing normal
`candidate_cleanup` contract, not a bulk-delete instruction. Reconfirm
exact current PR/remote preservation, candidate/registry absence and the
existing reference, task, audit, journal and verifier lock guards for
each individual reclaim. A preserved ref must still be valid. A completed
tombstone does not authorize deletion by itself. Retain the persistent
lock inode and unknown data. Measure the same root before/after if
claiming allocated-tree reduction, not unique extents or global df savings.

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
