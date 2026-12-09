"""Read-only, bounded source retention inventory (not a deletion plan).

Task metadata is a conservative pin hint, not proof of absence of readers.
Even a complete scan cannot authorize deletion: the cooperative source
directory admission excludes participating publishers and readers, but
task pin transfers, external readers, delivery/candidate/attempt evidence
and trusted remote recoverability still require independent proof.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import time
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from app.workspace.registry import WorkspacePolicyError, WorkspaceRegistry, resolve_registry_root
from examples.mcp_server.agent_paths import (
    task_archive_dir,
    task_tasks_dir,
)
from examples.mcp_server.agent_source_lifecycle import (
    SourceLifecycleError,
    open_directory,
    source_directory_admission,
)
from examples.mcp_server.agent_tasks import (
    resolve_task_source_contract,
    validate_base_ref,
    validate_task_id,
)
from examples.mcp_server.candidate_clone import (
    _CANDIDATE_CLONES_DIRNAME,
    _LINEAGE_LOCKS_DIRNAME,
    _METADATA_FILENAME,
    _PROJECT_ID_RE,
    CandidateCloneError,
    _candidate_clones_root,
    _project_id,
    _validate_branch,
    _workspace_root,
)
from examples.mcp_server.task_candidate import CONTRACT_FILENAME, CONTRACT_VERSION

_BUNDLE_NAME = re.compile(r"([0-9a-f]{40}|[0-9a-f]{64})\.bundle")
_MAX_TASK_BYTES = 1024 * 1024
_MAX_METADATA_BYTES = 32 * 1024 * 1024
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


@dataclass(frozen=True)
class BundleObservation:
    ref: str
    device: int
    inode: int
    size: int
    allocated_bytes: int
    mtime_ns: int
    ctime_ns: int


@dataclass(frozen=True)
class RetentionInventory:
    scan_complete: bool
    incomplete_reason: str | None
    protected_refs: tuple[str, ...]
    review_candidates: tuple[BundleObservation, ...]
    total_bundles: int
    allocated_bytes: int
    excluded_entries: int
    deletion_authorized: bool = False
    bundle_inventory_complete: bool = False
    candidate_scan_complete: bool = False
    candidate_records_validated: int = 0
    candidate_blockers: tuple[tuple[str, int], ...] = ()


@dataclass
class _CandidateScan:
    complete: bool = False
    records_validated: int = 0
    blockers: dict[str, int] = field(default_factory=dict)

    def block(self, reason: str) -> None:
        self.blockers[reason] = self.blockers.get(reason, 0) + 1


class _Incomplete(RuntimeError):
    pass


@dataclass
class _Budget:
    entries_left: int
    metadata_left: int = _MAX_METADATA_BYTES

    def entry(self) -> None:
        self.entries_left -= 1
        if self.entries_left < 0:
            raise _Incomplete("entry_budget_exhausted")


def _unique_metadata_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _Incomplete("ambiguous_task_metadata")
        result[key] = value
    return result


def _metadata_identity(st: os.stat_result) -> tuple[int, ...]:
    return (
        st.st_dev, st.st_ino, st.st_mode, st.st_nlink, st.st_size,
        st.st_mtime_ns, st.st_ctime_ns,
    )


def _read_metadata(fd: int, filename: str, budget: _Budget) -> dict:
    meta_fd = os.open(
        filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=fd
    )
    with os.fdopen(meta_fd, "rb", buffering=0) as handle:
        before = os.fstat(handle.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise _Incomplete("unsafe_task_metadata")
        size = before.st_size
        if size > min(_MAX_TASK_BYTES, budget.metadata_left):
            raise _Incomplete("metadata_budget_exhausted")
        # Reserve the exact maximum read before doing I/O. Failed/short/
        # unstable reads still spend the reservation, and unbuffered I/O
        # cannot read ahead beyond it. Growth is rejected by the stat checks.
        budget.metadata_left -= size
        raw = handle.read(size)
        after = os.fstat(handle.fileno())
        try:
            named = os.stat(filename, dir_fd=fd, follow_symlinks=False)
        except OSError:
            raise _Incomplete("unstable_task_metadata") from None
        if len(raw) != size or (
            _metadata_identity(before) != _metadata_identity(after)
            or _metadata_identity(before) != _metadata_identity(named)
        ):
            raise _Incomplete("unstable_task_metadata")
    data = json.loads(raw, object_pairs_hook=_unique_metadata_object)
    if not isinstance(data, dict):
        raise _Incomplete("invalid_task_metadata")
    return data


def _task_metadata(directory_fd: int, name: str, budget: _Budget) -> dict:
    validate_task_id(name)
    fd = os.open(name, _DIR_FLAGS, dir_fd=directory_fd)
    try:
        metadata = _read_metadata(fd, "task.json", budget)
        if metadata.get("task_id") != name:
            raise _Incomplete("invalid_task_identity")
        return metadata
    finally:
        os.close(fd)


def _delivery_pins(project: str, budget: _Budget, pins: set[str]) -> None:
    """Read immutable control-plane contracts even if worker state is absent.

    The hashed directory layout matches task_candidate._candidate_task_dir.
    No delivery-state directories are created by the inventory. Missing
    per-project records under an existing configured root mean no contracts;
    a missing root or an incomplete task record is not evidence of absence.
    """
    raw = os.environ.get("MCP_TASK_CANDIDATE_ROOT", "").strip()
    if not raw:
        raise _Incomplete("delivery_root_unconfigured")
    project_key = "project-" + hashlib.sha256(project.encode("utf-8")).hexdigest()[:24]
    with open_directory(Path(raw)) as root_fd:
        try:
            project_fd = os.open(project_key, _DIR_FLAGS, dir_fd=root_fd)
        except FileNotFoundError:
            return
        try:
            with os.scandir(project_fd) as entries:
                for entry in entries:
                    budget.entry()
                    if not re.fullmatch(r"task-[0-9a-f]{24}", entry.name):
                        raise _Incomplete("unknown_delivery_record")
                    task_fd = os.open(entry.name, _DIR_FLAGS, dir_fd=project_fd)
                    try:
                        contract = _read_metadata(task_fd, CONTRACT_FILENAME, budget)
                    finally:
                        os.close(task_fd)
                    task_id = contract.get("task_id")
                    if not isinstance(task_id, str):
                        raise _Incomplete("invalid_delivery_identity")
                    validate_task_id(task_id)
                    expected = "task-" + hashlib.sha256(task_id.encode("utf-8")).hexdigest()[:24]
                    if (
                        type(contract.get("version")) is not int
                        or contract["version"] != CONTRACT_VERSION
                        or contract.get("project") != project
                        or entry.name != expected
                    ):
                        raise _Incomplete("invalid_delivery_identity")
                    ref = contract.get("base_ref")
                    validate_base_ref(ref)
                    if not isinstance(ref, str) or not re.fullmatch(r"[0-9a-f]{40}", ref):
                        raise _Incomplete("unknown_delivery_source")
                    pins.add(ref)
        finally:
            os.close(project_fd)


def _candidate_staging_reason(name: str) -> str:
    """Classify names only; staging appearance is never evidence of ownership."""
    match = re.fullmatch(r"\.(candidate-[A-Za-z0-9_.-]+)\.tmp-[a-z0-9_]{8}", name)
    if match and _PROJECT_ID_RE.fullmatch(match.group(1)):
        return "candidate_staging_entry"
    if re.fullmatch(r"\.registered-source-[a-z0-9_]{8}", name):
        return "registered_source_staging_entry"
    if re.fullmatch(r"\.candidate-remote-[a-z0-9_]{8}", name):
        return "remote_source_staging_entry"
    return "unknown_candidate_entry"


def _candidate_pin_record(
    root_fd: int, name: str, project: str, budget: _Budget, pins: set[str],
) -> None:
    candidate_fd = os.open(name, _DIR_FLAGS, dir_fd=root_fd)
    try:
        git_fd = os.open(".git", _DIR_FLAGS, dir_fd=candidate_fd)
        try:
            record = _read_metadata(git_fd, _METADATA_FILENAME, budget)
        finally:
            os.close(git_fd)
    finally:
        os.close(candidate_fd)
    source, branch, base = (
        record.get("source_project"), record.get("branch"), record.get("base_sha")
    )
    if (
        type(record.get("version")) is not int
        or record["version"] != 1
        or record.get("project_id") != name
        or record.get("root") != f"{_CANDIDATE_CLONES_DIRNAME}/{name}"
        or not isinstance(source, str) or not source or len(source) > 128
        or not isinstance(branch, str) or _validate_branch(branch) != branch
        or not isinstance(base, str) or not re.fullmatch(r"[0-9a-f]{40}", base)
        or _project_id(source, branch, base) != name
    ):
        raise _Incomplete("invalid_candidate_identity")
    if source == project:
        pins.add(base)
    origin = record.get("clone_origin")
    if not isinstance(origin, str) or not origin.strip() or "\x00" in origin:
        raise _Incomplete("unknown_candidate_origin")
    name = Path(origin).name
    match = _BUNDLE_NAME.fullmatch(name)
    if match:
        pins.add(match.group(1))


def _candidate_pins(project: str, budget: _Budget, pins: set[str], scan: _CandidateScan) -> None:
    """Collect all independently readable candidate pins within the shared budget.

    An uncertain entry blocks all review hints, but must not hide valid pins
    or other blockers encountered later. Never open staging contents or
    origin paths, invoke Git, or infer ownership from a staging name.
    """
    root = _candidate_clones_root(_workspace_root(resolve_registry_root()))
    with open_directory(root) as root_fd, os.scandir(root_fd) as entries:
        for entry in entries:
            budget.entry()
            try:
                if entry.name == _LINEAGE_LOCKS_DIRNAME:
                    if not entry.is_dir(follow_symlinks=False):
                        scan.block("unsafe_candidate_lock_directory")
                    continue
                if not entry.is_dir(follow_symlinks=False):
                    scan.block("unsafe_candidate_entry")
                    continue
                if not entry.name.startswith("candidate-") or not _PROJECT_ID_RE.fullmatch(entry.name):
                    scan.block(_candidate_staging_reason(entry.name))
                    continue
                _candidate_pin_record(root_fd, entry.name, project, budget, pins)
                scan.records_validated += 1
            except _Incomplete as exc:
                if str(exc) == "metadata_budget_exhausted":
                    raise
                scan.block(str(exc))
            except (OSError, ValueError, TypeError, RecursionError, CandidateCloneError):
                scan.block("unverifiable_candidate_metadata")
    scan.complete = True
    if scan.blockers:
        # Keep a deterministic primary reason while returning all counts.
        raise _Incomplete(sorted(scan.blockers)[0])


def inventory_source_retention(
    project: str, *, now: float | None = None, min_age_days: int = 30,
    max_entries: int = 10000, max_candidates: int = 64,
) -> RetentionInventory:
    """Inspect one configured project; return oldest unpinned hints, never GC authority.

    All existing task and archive records protect their base and source refs,
    irrespective of state. Unknown legacy/malformed metadata fails closed.
    No blob contents, task messages, host paths or digest values are returned.
    Physical bundle totals are observed before pin resolution. They are complete
    only when bundle_inventory_complete is true, even if pin resolution fails.
    The scan is not a snapshot; concurrent writers may invalidate observations.
    """
    if type(min_age_days) is not int or not 1 <= min_age_days <= 3650:
        raise ValueError("invalid minimum age")
    if type(max_entries) is not int or not 1 <= max_entries <= 10000:
        raise ValueError("invalid entry budget")
    if type(max_candidates) is not int or not 1 <= max_candidates <= 256:
        raise ValueError("invalid candidate budget")
    cutoff_ns = int(((time.time() if now is None else now) - min_age_days * 86400) * 1e9)
    pins: set[str] = set()
    rows: list[BundleObservation] = []
    total = allocated = excluded = 0
    budget = _Budget(max_entries)
    bundle_inventory_complete = False
    candidate_scan = _CandidateScan()

    def result(
        complete: bool, reason: str | None, review: tuple[BundleObservation, ...] = (),
    ) -> RetentionInventory:
        return RetentionInventory(
            complete, reason, tuple(sorted(pins)), review, total, allocated, excluded,
            bundle_inventory_complete=bundle_inventory_complete,
            candidate_scan_complete=candidate_scan.complete,
            candidate_records_validated=candidate_scan.records_validated,
            candidate_blockers=tuple(sorted(candidate_scan.blockers.items())),
        )

    try:
        with source_directory_admission(project, exclusive=True) as source_fd:
            if source_fd is None:
                raise _Incomplete("source_root_unconfigured")
            with os.scandir(source_fd) as entries:
                for entry in entries:
                    budget.entry()
                    match = _BUNDLE_NAME.fullmatch(entry.name)
                    st = entry.stat(follow_symlinks=False)
                    if not match or not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                        excluded += 1
                        continue
                    total += 1
                    size_on_disk = st.st_blocks * 512
                    allocated += size_on_disk
                    ref = match.group(1)
                    if st.st_mtime_ns <= cutoff_ns:
                        rows.append(BundleObservation(
                            ref, st.st_dev, st.st_ino, st.st_size, size_on_disk,
                            st.st_mtime_ns, st.st_ctime_ns,
                        ))
            bundle_inventory_complete = True
            for folder in (task_tasks_dir(project), task_archive_dir(project)):
                with open_directory(Path(folder)) as fd, os.scandir(fd) as entries:
                    for entry in entries:
                        budget.entry()
                        contract = resolve_task_source_contract(_task_metadata(fd, entry.name, budget))
                        for key in ("base_ref", "source_ref"):
                            ref = contract[key]
                            if not ref:
                                raise _Incomplete("unknown_task_source")
                            pins.add(ref.lower())
            _delivery_pins(project, budget, pins)
            _candidate_pins(project, budget, pins, candidate_scan)
    except SourceLifecycleError as exc:
        return result(False, exc.reason)
    except _Incomplete as exc:
        return result(False, str(exc))
    except (OSError, ValueError, TypeError, RecursionError, CandidateCloneError, WorkspacePolicyError):
        return result(False, "unverifiable_inventory")
    rows = [row for row in rows if row.ref not in pins]
    rows.sort(key=lambda row: (row.mtime_ns, row.ref))
    return result(True, None, tuple(rows[:max_candidates]))


def main(argv: list[str] | None = None) -> int:
    """Fixed, read-only operator entrypoint; never a remote command dispatcher."""
    parser = argparse.ArgumentParser(description="Observe managed source retention (no GC authority)")
    parser.add_argument("--project", required=True, help="Exact registered local project id")
    parser.add_argument("--expected-build-sha", required=True, help="Expected deployed image BUILD_SHA")
    args = parser.parse_args(argv)
    report: dict[str, object] = {
        "schema_version": 1,
        "scan_started": False,
        "scan_complete": False,
        "observation_atomic": False,
        "deletion_authorized": False,
    }

    def refuse(reason: str) -> int:
        report["incomplete_reason"] = reason
        print(json.dumps(report, sort_keys=True))
        return 2

    build = os.environ.get("BUILD_SHA", "")
    if not re.fullmatch(r"[0-9a-f]{40}", build) or build != args.expected_build_sha:
        return refuse("build_mismatch")
    report["build_sha"] = build
    project = args.project
    if not isinstance(project, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", project):
        return refuse("project_unavailable")
    try:
        # A fresh registry, not a caller-supplied path or an old singleton.
        registry = WorkspaceRegistry.load(resolve_registry_root() / "projects.yaml")
        info = registry.project_info(project)
        if info.get("project_id") != project or not info.get("root") or info.get("type") == "coordination-only":
            return refuse("project_unavailable")
    except (WorkspacePolicyError, OSError, ValueError, TypeError, RecursionError, yaml.YAMLError):
        return refuse("project_unavailable")

    report["project"] = project
    report["scan_started"] = True
    observed = inventory_source_retention(project)
    # This operator summary intentionally excludes ref lists, paths, inode
    # identities and task contents. Bounded counts are diagnostic, not leases.
    report.update(
        scan_complete=observed.scan_complete,
        incomplete_reason=observed.incomplete_reason,
        bundle_inventory_complete=observed.bundle_inventory_complete,
        total_bundles=observed.total_bundles,
        allocated_bytes=observed.allocated_bytes,
        excluded_entries=observed.excluded_entries,
        protected_ref_count=len(observed.protected_refs),
        review_candidate_count=len(observed.review_candidates),
        review_candidate_limit=64,
        candidate_scan_complete=observed.candidate_scan_complete,
        candidate_records_validated=observed.candidate_records_validated,
        candidate_blockers=dict(observed.candidate_blockers),
    )
    print(json.dumps(report, sort_keys=True))
    return 0 if observed.scan_complete else 2


if __name__ == "__main__":
    raise SystemExit(main())
