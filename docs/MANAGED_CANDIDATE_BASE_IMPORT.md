# Importing the current base into an existing bundle candidate (#660)

Use the existing `git_fetch_ref(project=<managed-candidate>, remote="origin", branch=<source-default-branch>, expected_remote_head=<full-current-SHA>)`.

The bundle fallback accepts only a registered candidate with its original deterministic source/feature/base identity and exact managed bundle origin. The registered source must resolve to one trusted Gitea repository. For **default branch** imports, the clean local feature HEAD must match the published Gitea feature SHA **or contain it as an ancestor**. This preserves additional committed but not yet published local work without accepting divergent or unknown remote history. The requested default branch must match the caller's exact SHA. A separately pinned **feature branch** import is supported only with the fast-forward proof described below.

The existing trusted source publisher fetches into private staging, with credentials confined to that publisher. A self-contained exact-commit bundle is imported locally without credentials or FETCH_HEAD changes. The candidate's feature ref is verified in the same Git transaction that compare-and-swaps its remote-tracking ref. Source files/objects/refs, candidate worktree, index, feature history and origin are not rewritten. Candidate lineage locking also serializes preparation/cleanup, and temporary refs are removed before releasing that lock.

Symbolic tracking references are refused. Publication, rollback and temporary-ref cleanup use no-deref operations so a symbolic alias cannot redirect writes or deletions into a local branch.

The result records source/repository identity, observed feature SHA, previous and imported base SHA. It imports a base only: subsequently call `git_update_branch_by_merge` with the expected feature HEAD, review conflicts, rerun checks and push without force. Import success is not merge, CI or deployment success.

Changed/missing lineage, unrecognized branches, missing exact base, dirty work, unpublished local history not descending from the published feature, non-fast-forward feature history, SHA drift and tracking-ref races fail closed. A clean local feature branch ahead of its exact published feature is accepted for default-base import, but is never moved or pushed by import. The receipt records the remote feature SHA and `feature_head_relation` (`matching` or `local_ahead`). A failed postverification restores only the exact tracking value written by this operation; a different concurrent value is preserved. If ref cleanup or storage fails after publication, the typed failure reports that a tracking update was attempted: inspect state before retrying. Immutable imported objects can remain after a rejected import, as with ordinary Git fetch.

Tests use isolated real Git repositories, bundles and ref transactions with controlled Gitea/source-publication boundaries. They cover exact import/repeat/explicit merge, local-ahead preservation, divergent/unavailable remote feature rejection, identity tampering, missing registration, malformed metadata, dirty work, SHA/local-ref races, partial transfer/timeout and token redaction. Live MCP publication must be verified separately before reporting consumers unblocked.

## Recover an existing candidate whose remote feature HEAD advanced (#768)

If the feature was updated remotely after candidate creation (for example by
review or an earlier worker), do **not** force-push, rewrite the bundle origin,
or clone a second candidate. Confirm the exact current feature/default SHAs
in the trusted Gitea repository, then perform these three separate operations:

1. `git_fetch_ref(project=<existing-candidate>, remote="origin", branch=<exact-feature-branch>, expected_remote_head=<full-remote-feature-SHA>)` imports the exact published feature commit into `refs/remotes/origin/<feature>`. The tool checks that the remote commit **descends from the current clean local feature HEAD**. It rechecks remote default/feature leases and candidate identity before an atomic tracking-ref update. It does **not** move the local feature branch or index/worktree.
2. `git_refresh_branch_to_head(project=<existing-candidate>, branch=<feature>, expected_current_head=<old-local-feature-SHA>, target_head=<verified-remote-feature-SHA>)` applies the already-imported fast-forward through its own write preflight and postconditions. A divergent remote feature or local worktree change is not eligible.
3. Only after the feature HEAD matches the remote, call the original `git_fetch_ref(..., branch=<default-branch>, expected_remote_head=<full-current-default-SHA>)`, followed by the guarded `git_update_branch_by_merge(..., source_branch="origin/<default-branch>", expected_head=<exact-current-feature-SHA>)` and normal tests/CI.

The feature-import response identifies `import_mode=managed_candidate_feature_fast_forward`.
A Gitea branch not equal to the repo's default or the exact candidate feature
is refused. Local feature commits not contained in the remote feature are
never discarded. A rejected or interrupted transfer may add immutable Git
objects but must not silently update `refs/remotes/origin/<feature>` or the
working branch. Every operation must be verified independently; an imported
commit is not an accepted PR or permission to merge/deploy.

## Creation and recovery after a stale registered source (#699)

For `prepare_candidate_clone`, `base_ref="origin/main"` and
`base_ref="refs/remotes/origin/main"` refer to `refs/heads/main` in the
registered source's trusted Gitea repository. This interpretation applies
only to base selection, not generic remote probes or delivery-branch cleanup.
Use `refs/heads/origin/main` to name a literal remote branch `origin/main`.
An absent or unknown tracking target never falls back to the cached local
tracking ref. Explicit immutable SHA bases and local-only named bases retain
their existing contracts.

Creation records the actual disposable bundle origin in candidate metadata.
The importer accepts either the original managed content-addressed origin or
an exact recorded factory staging origin, bound to the deterministic source,
branch, base and initial HEAD. It never fetches from the disposable origin,
which may no longer exist. Recovery preserves this record; it never invents
one from a legacy clone's current Git configuration. The existing exact
default/feature SHA leases and ref transactions remain required.

Failures now identify a bounded `stage` (identity, candidate state, remote
lease, source publication, bundle import, recheck, tracking publication or
postverification), without exposing credentials or arbitrary exception text.
Legacy staging origins without creation proof remain refused. For a
never-modified legacy clone, use `candidate_cleanup` with the exact project,
source, branch and HEAD and `abandon_unmodified=true`, then prepare the same
feature from a freshly verified base. Do not manually rewrite metadata,
origin or history to satisfy a guard.

Unmodified cleanup uses the recorded full `base_sha`, original `head` and
deterministic project ID, rather than requiring the descriptive `base_ref`
to be a SHA. It checks clean/current state, local refs and unreachable Git
objects, remote feature absence, active evidence, inbound dependencies and
external references before deletion; all existing cleanup journal and
idempotency guards remain. Any unique work or ambiguous ownership must be
preserved for review. A source's symbolic ref may have advanced since
creation without invalidating the immutable original base proof.

Neither path needs a writable source `FETCH_HEAD`: trusted remote objects are
materialized in private staging. `git_write_capabilities` covers its advertised
index/objects/refs/HEAD components, not permission to overwrite arbitrary
source metadata. Do not chmod/chown the registered source to repair this flow.

## Explicitly discard a redundant historical merge (#1150)

A local merge SHA may differ from the delivered PR even though its tree is
exactly its immutable creation base and both of its parents have already
been delivered. Do not manufacture a remote ref or rewrite history just to
make the old exact-commit delivery guard pass.

For this **specific** case, the admin/repo-scoped `candidate_cleanup` accepts
an optional `equivalent_merge` object together with the existing exact
project, source project, branch and HEAD:

```json
{
  "base_sha": "<full creation base commit SHA>",
  "tree_sha": "<full identical base and local HEAD tree SHA>",
  "other_parent_sha": "<full second parent commit SHA>",
  "reason": "<explicit owner-approved reason to discard the local merge history>"
}
```

All three object IDs must be exact lowercase 40-hex IDs; the printable reason
must be 20–500 characters. Do not include secrets in this audited reason.
This mode is explicit and mutually exclusive with `preserved_ref` and
`abandon_unmodified`. It discards the redundant local **merge commit**, not
asserts that the commit itself was delivered. It does not publish an archive,
reset a branch, or create another clone.

Before unregistering and again before removal, the server verifies the
trusted remote default main/master tip, both parents' ancestry and the
creation-base tree against the locally available canonical Git objects.
The tip must remain unchanged across each proof. If those exact objects
are unavailable locally, use the existing governed source fetch/review
path; this cleanup does not fetch or create a verifier copy. The candidate
must have its deterministic creation identity, the exact clean HEAD with
exactly two ordered parents (creation base, delivered second parent), and
the identical base tree. It rejects shallow/grafted/replaced history, unrelated
refs, unreachable objects, ignored/untracked files and changed tracked
content. Only the exact feature ref, redundant local archive aliases at
the same HEAD, and origin tracking refs to either proven parent qualify.

The ordinary absent remote delivery branch, no open PR reference, active
task/plan, dependency, filesystem, verifier/lineage/registry leases and
required audit guards remain mandatory. Because fleet leases do not yet bind
an authoritative candidate identity, the explicit mode additionally requires
a verified idle fleet snapshot on the MCP owning event loop at each reference
check; missing or ambiguous fleet state is not idle. The exact proof and reason are
recorded in the cleanup tombstone and receipt. After an interrupted deletion,
only the same contract can resume; a surviving subset with missing Git
metadata must match the delivered tree byte-for-byte. Unknown remote state,
unique work or changed evidence must be preserved, not forced through this
mode. Neither an equal tree alone nor an owner's reason alone authorizes
deletion.

The default exact merged-PR, preserved archive and never-modified cleanup
contracts remain unchanged. Live MCP schema and release acceptance must be
verified before applying the new option to a real candidate.
