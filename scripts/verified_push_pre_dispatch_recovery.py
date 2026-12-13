"""Offline operator evidence for an interrupted v1 verified-push invocation.

Never write the journal, call Git push, or grant replay authority. Only the
audited writer implementation below is supported; an unknown implementation,
changed evidence, dispatching receipt, or incomplete server ref history refuses.
The operator must independently establish the deployed writer build and
continuity of the private journal and authoritative Gitea storage.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
from pathlib import Path
from typing import Any

# Reviewed complete protocol snapshots, never independent per-file allowlists.
# fa7fe151: original durable dispatch barrier.
# 1e8c4ed2 through ba5ea7e4: cooperative pre-callback cancellation records a
# terminal observation; the dispatch barrier and receipt format are unchanged.
# 436a32e7: adapter changes confined to branch-deletion preflight/audit.
# #973: caller-bound locked snapshot added to receipt_only; writer and dispatch unchanged.
_WRITER_PROTOCOLS = (
    {
        "app/gitea_verified_push_journal.py": "885b97c1a77e993a4b39e65f0ae1704ef1de271d",
        "app/gitea_workflow_dispatch.py": "f94238eb8b8fa72531441308a9e75ee9d1074246",
        "examples/mcp_server/mcp_infra/adapters/remote.py": "c23a1a1ca669285ac9e4ea3f00904874ef1aeb0b",
    },
    {
        "app/gitea_verified_push_journal.py": "ffe624cd0e5911c53a7ebdb607e55525f043d483",
        "app/gitea_workflow_dispatch.py": "f94238eb8b8fa72531441308a9e75ee9d1074246",
        "examples/mcp_server/mcp_infra/adapters/remote.py": "c23a1a1ca669285ac9e4ea3f00904874ef1aeb0b",
    },
    {
        "app/gitea_verified_push_journal.py": "ffe624cd0e5911c53a7ebdb607e55525f043d483",
        "app/gitea_workflow_dispatch.py": "f94238eb8b8fa72531441308a9e75ee9d1074246",
        "examples/mcp_server/mcp_infra/adapters/remote.py": "5e1c27a5683118bd00f6ef20e83117801e077de7",
    },
    {
        "app/gitea_verified_push_journal.py": "07cbd6b879104e0efcb2f2c192d9eded1d7273e6",
        "app/gitea_workflow_dispatch.py": "f94238eb8b8fa72531441308a9e75ee9d1074246",
        "examples/mcp_server/mcp_infra/adapters/remote.py": "5e1c27a5683118bd00f6ef20e83117801e077de7",
    },
    # e1ad9908: only three fail-closed PR merged-state checks changed;
    # neither the verified-push path nor the journal/dispatch barrier changed.
    {
        "app/gitea_verified_push_journal.py": "07cbd6b879104e0efcb2f2c192d9eded1d7273e6",
        "app/gitea_workflow_dispatch.py": "f94238eb8b8fa72531441308a9e75ee9d1074246",
        "examples/mcp_server/mcp_infra/adapters/remote.py": "571db1bc2a891a03f52d881f6e723e06041e6f6b",
    },
)
_SHA = re.compile(r"[0-9a-f]{40}\Z")
_HASH = re.compile(r"[0-9a-f]{64}\Z")
_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{7,127}\Z")
_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,255}\Z")
_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK


class RecoveryRefused(ValueError):
    """The evidence cannot establish the exact pre-dispatch observation."""


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise RecoveryRefused(reason)


def _identity(st: os.stat_result) -> tuple[int, ...]:
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _read(fd: int, name: str, limit: int, *, private_uid: int | None = None) -> tuple[bytes, tuple[int, ...]]:
    raw_fd = os.open(name, _FLAGS, dir_fd=fd)
    with os.fdopen(raw_fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        _require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1, "unsafe_evidence_file")
        if private_uid is not None:
            _require(before.st_uid == private_uid and not before.st_mode & 0o077, "unsafe_private_file")
        _require(before.st_size <= limit, "evidence_budget_exhausted")
        raw = stream.read(limit + 1)
        identity = _identity(before)
        _require(len(raw) == before.st_size and _identity(os.fstat(stream.fileno())) == identity,
                 "evidence_changed")
        _require(_identity(os.stat(name, dir_fd=fd, follow_symlinks=False)) == identity,
                 "evidence_replaced")
    return raw, identity


def _git(
    repo: Path, args: list[str], data: bytes | None = None, *, reject_stderr: bool = False,
    raw_output: bool = False,
) -> bytes:
    result = subprocess.run(
        ["git", "--no-replace-objects", "--git-dir=" + str(repo),
         "-c", "core.commitGraph=false", *args],
        input=data, capture_output=True, check=True, timeout=15,
        env={"PATH": os.defpath, "LANG": "C", "GIT_CONFIG_NOSYSTEM": "1",
             "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_NO_LAZY_FETCH": "1",
             "GIT_TERMINAL_PROMPT": "0"},
    )
    _require(len(result.stdout) <= 65536, "git_output_budget_exhausted")
    _require(not reject_stderr or not result.stderr, "git_observation_warning")
    return result.stdout if raw_output else result.stdout.strip()


def _reference_identity(repo: Path) -> tuple[int, int]:
    # The operator supplies canonical authoritative Gitea storage paths.
    # Refuse aliases rather than silently resolving them into another repo.
    _require(repo.is_absolute() and repo.resolve(strict=True) == repo, "reference_path_not_canonical")
    info = repo.lstat()
    _require(stat.S_ISDIR(info.st_mode), "reference_not_directory")
    return info.st_dev, info.st_ino


def _verify_bare_reference(repo: Path) -> None:
    _require(_git(repo, ["rev-parse", "--is-bare-repository"]) == b"true", "reference_not_bare")
    _require(_git(repo, ["rev-parse", "--is-shallow-repository"]) == b"false", "reference_shallow")


def _verify_writer(repo: Path, writer_build: str, observed_build: str) -> None:
    _verify_bare_reference(repo)
    for build in (writer_build, observed_build):
        _require(_git(repo, ["cat-file", "-t", build]) == b"commit", "writer_not_commit")
        observed = {
            path: _git(repo, ["rev-parse", "--verify", f"{build}:{path}"]).decode("ascii")
            for path in _WRITER_PROTOCOLS[0]
        }
        _require(observed in _WRITER_PROTOCOLS, "writer_protocol_not_qualified")


def _verify_reflog(raw: bytes, previous: str, head: str) -> int:
    _require(raw.endswith(b"\n"), "incomplete_reflog")
    updates = [line.split(b" ", 2)[:2] for line in raw.splitlines()]
    _require(bool(updates) and all(len(row) == 2 and
             all(_SHA.fullmatch(x.decode("ascii")) for x in row) for row in updates),
             "invalid_reflog")
    _require(updates[0][0] == b"0" * 40 and
             all(a[1] == b[0] for a, b in zip(updates, updates[1:], strict=False)),
             "incomplete_reflog")
    _require(updates[-1][1] == previous.encode(), "remote_ref_changed")
    _require(all(head.encode() not in row for row in updates), "expected_head_seen_in_reflog")
    return len(updates)


def _observe_authoritative_ref(
    repo: Path, branch: str, previous: str, head: str,
    *, expected_reflog_sha256: str | None,
) -> tuple[str, int]:
    """Qualify the current authoritative Git state; never write refs."""
    ref = "refs/heads/" + branch
    _require(_git(repo, ["rev-parse", "--verify", ref]) == previous.encode(), "remote_ref_changed")
    reflog_root = repo / "logs" / "refs" / "heads"
    reflog = reflog_root / branch
    _require(reflog.resolve(strict=True) == reflog, "reflog_path_not_canonical")
    rfd = os.open(reflog_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        log, li = _read(rfd, branch, 65536)
        sha = hashlib.sha256(log).hexdigest()
        if expected_reflog_sha256 is not None:
            _require(sha == expected_reflog_sha256, "reflog_changed")
        count = _verify_reflog(log, previous, head)
        _require(_git(repo, ["cat-file", "--batch-check=%(objectname) %(objecttype)"],
                      (head + "\n").encode()) == (head + " missing").encode(),
                 "expected_object_present_or_unverifiable")
        _require(_git(repo, ["rev-parse", "--verify", ref]) == previous.encode(), "remote_ref_changed")
        _require(_identity(os.stat(branch, dir_fd=rfd, follow_symlinks=False)) == li
                 and _identity(reflog.lstat()) == li, "reflog_changed")
        return sha, count
    finally:
        os.close(rfd)


def observe(*, journal_root: Path, repo: Path, operation_key: str, head: str,
            contract_json: str, receipt_sha256: str, previous: str, branch: str,
            reflog_sha256: str, writer_build: str, observed_build: str,
            lock_inode: int, receipt_inode: int, receipt_ctime_ns: int,
            writer_repo: Path | None = None) -> dict[str, Any]:
    _require(bool(_KEY.fullmatch(operation_key)), "invalid_operation_key")
    _require(all(_SHA.fullmatch(x) for x in (head, previous, writer_build, observed_build)),
             "invalid_commit_identity")
    _require(all(_HASH.fullmatch(x) for x in (receipt_sha256, reflog_sha256)),
             "invalid_evidence_identity")
    _require(bool(_BRANCH.fullmatch(branch)) and ".." not in branch and
             all(part and not part.startswith(".") and not part.endswith(".lock")
                 for part in branch.split("/")), "invalid_branch")
    _require(head != previous, "ambiguous_head_identity")
    _require(len(contract_json.encode()) <= 65536, "contract_budget_exhausted")
    contract = json.loads(contract_json)
    _require(isinstance(contract, list) and len(contract) == 8 and
             all(isinstance(x, str) and x for x in contract[:6]) and
             all(isinstance(x, list) and all(isinstance(y, str) and y for y in x)
                 for x in contract[6:]), "invalid_contract")
    _require(contract[1] == repo.parent.name and contract[2] + ".git" == repo.name and
             contract[3:6] == [branch, previous, head], "contract_target_mismatch")
    contract_sha256 = hashlib.sha256(
        json.dumps(contract, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()
    # A target's Git objects cannot attest the code that wrote its receipt.
    # Same-repository recovery stays compatible. Cross-project recovery
    # requires the separate canonical Gateway repository in the same owner
    # namespace of the operator-verified authoritative storage.
    writer_reference = repo if writer_repo is None else writer_repo
    _require(writer_reference.name == "agent-ssh-gateway.git" and
             writer_reference.parent == repo.parent, "writer_repository_mismatch")
    target_identity = _reference_identity(repo)
    writer_identity = _reference_identity(writer_reference)
    separate = writer_reference != repo
    _require(not separate or target_identity != writer_identity, "writer_reference_alias")
    _verify_bare_reference(repo)
    _verify_writer(writer_reference, writer_build, observed_build)
    name = hashlib.sha256(json.dumps(operation_key, separators=(",", ":")).encode()).hexdigest()
    dfd = os.open(journal_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        directory = os.fstat(dfd)
        _require(not directory.st_mode & 0o077, "unsafe_journal_root")
        lock = os.open(name + ".lock", _FLAGS, dir_fd=dfd)
        try:
            ls = os.fstat(lock)
            _require(stat.S_ISREG(ls.st_mode) and ls.st_nlink == 1 and
                     ls.st_uid == directory.st_uid and not ls.st_mode & 0o077, "unsafe_operation_lock")
            _require(ls.st_ino == lock_inode, "operation_lock_identity_changed")
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            raw, ri = _read(dfd, name + ".json", 8192, private_uid=directory.st_uid)
            _require(ri[1] == receipt_inode and ri[4] == receipt_ctime_ns, "receipt_identity_changed")
            _require(hashlib.sha256(raw).hexdigest() == receipt_sha256, "receipt_changed")
            record = json.loads(raw)
            _require(isinstance(record, dict) and set(record) == {
                "version", "actor", "contract_sha256", "expected_head_sha", "phase",
                "audit_intent_id", "terminal"}, "invalid_receipt")
            _require(type(record["version"]) is int and record["version"] == 1 and
                     isinstance(record["actor"], str) and bool(_HASH.fullmatch(record["actor"])) and
                     record["contract_sha256"] == contract_sha256 and record["expected_head_sha"] == head,
                     "receipt_identity_mismatch")
            _require(record["phase"] == "started" and record["audit_intent_id"] is None and
                     record["terminal"] is None, "not_pre_dispatch")
            ref = "refs/heads/" + branch
            _, count = _observe_authoritative_ref(
                repo, branch, previous, head, expected_reflog_sha256=reflog_sha256,
            )
            _require(_identity(os.stat(name + ".json", dir_fd=dfd, follow_symlinks=False)) == ri and
                     _identity(os.stat(name + ".lock", dir_fd=dfd, follow_symlinks=False)) == _identity(ls),
                     "journal_changed")
            _require(_reference_identity(repo) == target_identity and
                     _reference_identity(writer_reference) == writer_identity,
                     "reference_identity_changed")
            return {
                "state": "pre_dispatch_recovery_evidence_verified",
                "operation_key": operation_key, "contract_sha256": contract_sha256,
                "receipt_sha256": receipt_sha256, "reflog_sha256": reflog_sha256,
                "expected_head_sha": head, "observed_remote_sha": previous, "destination_ref": ref,
                "writer_build": writer_build, "observed_build": observed_build,
                "writer_reference_separate": separate,
                "original_receipt_state": "started", "original_terminal_receipt": False,
                "recovery_scope": "qualified_writer_dispatch_barrier_and_exact_ref_audit",
                "lock_inode": ls.st_ino, "receipt_inode": ri[1], "ref_updates": count,
                "expected_object_absent": True, "authorizes_mutation": False, "replay_allowed": False,
            }
        finally:
            os.close(lock)
    finally:
        os.close(dfd)


def _validate_operator_target(
    *, repo: Path, operation_key: str, head: str, contract_json: str,
    previous: str, branch: str, writer_build: str, observed_build: str,
    writer_repo: Path | None,
) -> tuple[Path, tuple[int, int], tuple[int, int], str]:
    _require(bool(_KEY.fullmatch(operation_key)), "invalid_operation_key")
    _require(all(_SHA.fullmatch(x) for x in (head, previous, writer_build, observed_build)),
             "invalid_commit_identity")
    _require(head != previous, "ambiguous_head_identity")
    _require(bool(_BRANCH.fullmatch(branch)) and ".." not in branch and
             all(part and not part.startswith(".") and not part.endswith(".lock")
                 for part in branch.split("/")), "invalid_branch")
    _require(len(contract_json.encode()) <= 65536, "contract_budget_exhausted")
    contract = json.loads(contract_json)
    _require(isinstance(contract, list) and len(contract) == 8 and
             all(isinstance(x, str) and x for x in contract[:6]) and
             all(isinstance(x, list) and all(isinstance(y, str) for y in x)
                 for x in contract[6:]), "invalid_contract")
    _require(contract[1] == repo.parent.name and contract[2] + ".git" == repo.name and
             contract[3:6] == [branch, previous, head], "contract_target_mismatch")
    # Prove canonical storage and writer tuple before touching the record.
    writer = repo if writer_repo is None else writer_repo
    _require(writer.name == "agent-ssh-gateway.git" and writer.parent == repo.parent,
             "writer_repository_mismatch")
    target_identity = _reference_identity(repo)
    writer_identity = _reference_identity(writer)
    _require(writer == repo or target_identity != writer_identity, "writer_reference_alias")
    _verify_bare_reference(repo)
    _verify_writer(writer, writer_build, observed_build)

    contract_sha = hashlib.sha256(
        json.dumps(contract, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()
    return writer, target_identity, writer_identity, contract_sha


def observe_remote_only(
    *, repo: Path, operation_key: str, head: str, contract_json: str,
    previous: str, branch: str, writer_build: str, observed_build: str,
    writer_repo: Path | None = None, attest_continuity: bool = False,
) -> dict[str, Any]:
    """Independent Git-side evidence; requires no private journal access."""
    _require(attest_continuity is True, "operator_continuity_attestation_required")
    writer, target_identity, writer_identity, contract_sha = _validate_operator_target(
        repo=repo, operation_key=operation_key, head=head, contract_json=contract_json,
        previous=previous, branch=branch, writer_build=writer_build, observed_build=observed_build,
        writer_repo=writer_repo,
    )
    sha, count = _observe_authoritative_ref(
        repo, branch, previous, head, expected_reflog_sha256=None,
    )
    _require(_reference_identity(repo) == target_identity and
             _reference_identity(writer) == writer_identity, "reference_identity_changed")
    return {
        "state": "remote_pre_dispatch_evidence_verified",
        "operation_key": operation_key, "contract_sha256": contract_sha,
        "expected_head_sha": head, "observed_remote_sha": previous,
        "destination_ref": "refs/heads/" + branch,
        "reflog_sha256": sha, "ref_updates": count,
        "writer_build": writer_build, "observed_build": observed_build,
        "writer_reference_separate": writer != repo, "expected_object_absent": True,
        "operator_continuity_attested": True, "journal_evidence_verified": False,
        "authorizes_mutation": False, "replay_allowed": False,
    }


def collect_and_observe(
    *, journal_root: Path, repo: Path, operation_key: str, head: str,
    contract_json: str, previous: str, branch: str, writer_build: str,
    observed_build: str, writer_repo: Path | None = None,
    attest_continuity: bool = False,
) -> dict[str, Any]:
    """Collect exact pins on the authorized host, then revalidate them.

    Only the operator's existing OS permissions are used. The existing
    exclusive lock, private record and authoritative reflog must exist;
    there is no creation, raw evidence output or recovery authorization.
    """
    _require(attest_continuity is True, "operator_continuity_attestation_required")
    writer, target_identity, writer_identity, _ = _validate_operator_target(
        repo=repo, operation_key=operation_key, head=head, contract_json=contract_json,
        previous=previous, branch=branch, writer_build=writer_build, observed_build=observed_build,
        writer_repo=writer_repo,
    )

    name = hashlib.sha256(json.dumps(operation_key, separators=(",", ":")).encode()).hexdigest()
    dfd = os.open(journal_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        directory = os.fstat(dfd)
        _require(not directory.st_mode & 0o077, "unsafe_journal_root")
        lock = os.open(name + ".lock", _FLAGS, dir_fd=dfd)
        try:
            ls = os.fstat(lock)
            _require(stat.S_ISREG(ls.st_mode) and ls.st_nlink == 1 and
                     ls.st_uid == directory.st_uid and not ls.st_mode & 0o077,
                     "unsafe_operation_lock")
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            raw, ri = _read(dfd, name + ".json", 8192, private_uid=directory.st_uid)
            rfd = os.open(repo / "logs" / "refs" / "heads",
                          os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                log, _ = _read(rfd, branch, 65536)
            finally:
                os.close(rfd)
            _require(_identity(os.stat(name + ".lock", dir_fd=dfd, follow_symlinks=False))
                     == _identity(ls), "journal_changed")
            _require(_identity(journal_root.lstat()) == _identity(directory), "journal_changed")
        finally:
            os.close(lock)
    finally:
        os.close(dfd)

    # Reacquire the same lock through the existing strict observer and
    # compare the collected pins. An intervening change is a denial.
    result = observe(
        journal_root=journal_root, repo=repo, operation_key=operation_key, head=head,
        contract_json=contract_json, receipt_sha256=hashlib.sha256(raw).hexdigest(),
        previous=previous, branch=branch, reflog_sha256=hashlib.sha256(log).hexdigest(),
        writer_build=writer_build, observed_build=observed_build, lock_inode=ls.st_ino,
        receipt_inode=ri[1], receipt_ctime_ns=ri[4], writer_repo=writer_repo,
    )
    _require(_reference_identity(repo) == target_identity and
             _reference_identity(writer) == writer_identity and
             _identity(journal_root.lstat()) == _identity(directory), "reference_identity_changed")
    return {
        **result,
        "pin_source": "operator_local_collection",
        "operator_continuity_attested": True,
        "receipt_inode": str(ri[1]),
        "receipt_ctime_ns": str(ri[4]),
        "lock_inode": str(ls.st_ino),
    }


def _first_ref_absence_path(repo: Path, relative: str) -> tuple[tuple[int, ...], ...]:
    """Observe missing metadata through non-aliasing directory descriptors."""
    parts = relative.split("/")
    _require(all(part and part not in {".", ".."} for part in parts), "invalid_metadata_path")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fds = [os.open(repo, flags)]
    try:
        pins = [_identity(os.fstat(fds[0]))]
        for index, name in enumerate(parts):
            try:
                info = os.stat(name, dir_fd=fds[-1], follow_symlinks=False)
            except FileNotFoundError:
                for fd, pin in zip(fds, pins, strict=True):
                    _require(_identity(os.fstat(fd)) == pin, "metadata_parent_changed")
                _require(_identity(repo.lstat()) == pins[0], "repository_changed")
                for i, fd in enumerate(fds[1:]):
                    _require(
                        _identity(os.stat(parts[i], dir_fd=fds[i], follow_symlinks=False))
                        == _identity(os.fstat(fd)), "metadata_parent_replaced",
                    )
                return tuple(pins)
            _require(index < len(parts) - 1 and stat.S_ISDIR(info.st_mode),
                     "metadata_present_or_unsafe")
            fd = os.open(name, flags, dir_fd=fds[-1])
            fds.append(fd)
            _require(_identity(os.fstat(fd)) == _identity(info), "metadata_parent_replaced")
            pins.append(_identity(info))
        raise RecoveryRefused("metadata_present_or_unsafe")
    finally:
        for fd in reversed(fds):
            os.close(fd)


def _first_ref_file_pin(path: Path, *, optional: bool = False) -> tuple[int, ...] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        _require(optional, "metadata_missing")
        return None
    _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "metadata_present_or_unsafe")
    return _identity(info)


def _observe_advanced_base_scope(
    repo: Path, previous: str, observed: str, contract_json: str,
) -> str:
    """Compare exact literal delivery paths, not a prospective merge or replay lease."""
    scope = json.loads(contract_json)[6]
    _require(bool(scope) and len(scope) <= 256 and len(set(scope)) == len(scope),
             "invalid_advanced_base_scope")
    _require(all(
        len(path.encode()) <= 1024
        and not any(ord(ch) < 32 or ord(ch) == 127 or ch in "*?[]:\\" for ch in path)
        and all(part not in ("", ".", "..", ".git") for part in path.split("/"))
        for path in scope
    ), "invalid_advanced_base_scope")
    for path in ("info/grafts", "objects/info/alternates", "objects/info/http-alternates"):
        _require(_first_ref_file_pin(repo / path, optional=True) is None,
                 "advanced_base_external_history")
    _require(not any((repo / "objects/pack").glob("*.promisor")),
             "advanced_base_external_history")
    for commit in (previous, observed):
        _require(_git(repo, ["cat-file", "-t", commit], reject_stderr=True) == b"commit",
                 "base_not_commit")
    _require(_git(repo, ["merge-base", previous, observed], reject_stderr=True)
             == previous.encode(), "advanced_base_not_descendant")
    changed = _git(repo, ["diff", "--no-ext-diff", "--no-textconv", "--no-renames",
                          "--no-relative", "--ignore-submodules=none", "--name-only", "-z",
                          previous, observed, "--"], reject_stderr=True, raw_output=True)
    paths = changed.rstrip(b"\x00").split(b"\x00") if changed else []
    _require(not changed or changed.endswith(b"\x00"), "invalid_changed_paths")
    for raw in paths:
        for allowed in scope:
            name = allowed.encode()
            _require(not (raw == name or raw.startswith(name + b"/")
                          or name.startswith(raw + b"/")), "advanced_base_scope_changed")
    return hashlib.sha256(changed).hexdigest()


def observe_first_ref_absence(
    *, repo: Path, operation_key: str, head: str, contract_json: str,
    previous: str, branch: str, writer_build: str, observed_build: str,
    base_ref: str, writer_repo: Path | None = None, observed_base_sha: str | None = None,
) -> dict[str, Any]:
    """Current absence only, never historical continuity or replay permission."""
    writer, target_identity, writer_identity, contract_sha = _validate_operator_target(
        repo=repo, operation_key=operation_key, head=head, contract_json=contract_json,
        previous=previous, branch=branch, writer_build=writer_build, observed_build=observed_build,
        writer_repo=writer_repo,
    )
    ref = "refs/heads/" + branch
    _require(observed_base_sha is None or bool(_SHA.fullmatch(observed_base_sha)),
             "invalid_observed_base_sha")
    pinned_base = previous if observed_base_sha is None else observed_base_sha
    _require(observed_base_sha is None or pinned_base != previous, "advanced_base_not_advanced")
    _require(base_ref.startswith("refs/heads/") and base_ref != ref, "invalid_base_ref")
    _git(repo, ["check-ref-format", ref], reject_stderr=True)
    _git(repo, ["check-ref-format", base_ref], reject_stderr=True)
    _require(_git(repo, ["rev-parse", "--show-ref-format"], reject_stderr=True) == b"files",
             "unsupported_ref_storage")
    _require(_git(repo, ["rev-parse", "--show-object-format"], reject_stderr=True) == b"sha1",
             "unsupported_object_format")

    def snapshot() -> tuple[Any, ...]:
        root_pin = _identity(repo.lstat())
        head_pin = _first_ref_file_pin(repo / "HEAD")
        packed_pin = _first_ref_file_pin(repo / "packed-refs", optional=True)
        _require(_git(repo, ["symbolic-ref", "HEAD"], reject_stderr=True) == base_ref.encode(),
                 "default_ref_changed")
        _require(_git(repo, ["rev-parse", "--verify", base_ref], reject_stderr=True)
                 == pinned_base.encode(), "default_head_changed")
        scope_digest = (_observe_advanced_base_scope(repo, previous, pinned_base, contract_json)
                        if observed_base_sha is not None else None)
        # A successful empty enumeration, not an arbitrary nonzero Git exit,
        # observes both loose and packed references. Reject descendant refs too.
        _require(not _git(repo, ["for-each-ref", "--format=%(refname)", ref],
                          reject_stderr=True), "destination_ref_present")
        _require(_git(repo, ["cat-file", "--batch-check=%(objectname) %(objecttype)"],
                      (head + "\n").encode(), reject_stderr=True) == (head + " missing").encode(),
                 "expected_object_present_or_unverifiable")
        paths = (ref, "logs/" + ref, ref + ".lock", "logs/" + ref + ".lock",
                 "packed-refs.lock", "HEAD.lock", base_ref + ".lock")
        pins = tuple(_first_ref_absence_path(repo, path) for path in paths)
        _require(_identity(repo.lstat()) == root_pin
                 and _first_ref_file_pin(repo / "HEAD") == head_pin
                 and _first_ref_file_pin(repo / "packed-refs", optional=True) == packed_pin,
                 "metadata_changed")
        _require(_git(repo, ["rev-parse", "--verify", base_ref], reject_stderr=True)
                 == pinned_base.encode(), "default_head_changed")
        return root_pin, head_pin, packed_pin, pins, scope_digest

    first = snapshot()
    _require(snapshot() == first, "first_ref_observation_changed")
    _require(_reference_identity(repo) == target_identity and
             _reference_identity(writer) == writer_identity, "reference_identity_changed")
    return {
        "state": "remote_first_ref_absence_observed",
        "operation_key": operation_key, "contract_sha256": contract_sha,
        "expected_head_sha": head, "expected_base_sha": previous,
        "observed_remote_sha": None, "destination_ref": ref, "base_ref": base_ref,
        "writer_build": writer_build, "observed_build": observed_build,
        "writer_reference_separate": writer != repo, "expected_object_absent": True,
        "historical_continuity_attested": False, "journal_evidence_verified": False,
        "observation_atomic": False, "authorizes_mutation": False, "replay_allowed": False,
        **({"observed_base_sha": pinned_base, "base_advanced": True, "scope_unchanged": True,
            "changed_paths_sha256": first[-1]} if observed_base_sha is not None else {}),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--journal-root", type=Path)
    for name in ("repo", "operation-key", "head", "contract-json",
                 "previous", "branch", "writer-build", "observed-build"):
        parser.add_argument("--" + name, required=True, type=Path if name == "repo" else str)
    parser.add_argument("--writer-repo", type=Path,
                        help="Canonical Gateway bare repository for cross-project evidence")
    for name in ("receipt-sha256", "reflog-sha256"):
        parser.add_argument("--" + name)
    for name in ("lock-inode", "receipt-inode", "receipt-ctime-ns"):
        parser.add_argument("--" + name, type=int)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--collect-pins", action="store_true",
                       help="Collect and recheck pins using the authorized host's existing access")
    modes.add_argument("--remote-only", action="store_true",
                       help="Observe authoritative Git state without reading the private journal")
    modes.add_argument("--first-ref", action="store_true",
                       help="Observe current absence of a first destination ref; never attest history")
    parser.add_argument("--base-ref", help="Exact default ref for first-ref mode")
    parser.add_argument("--observed-base-sha", help="Explicit advanced default SHA for first-ref observation only")
    parser.add_argument("--attest-continuity", action="store_true",
                        help="Operator independently established writer and storage continuity")
    args = vars(parser.parse_args())
    collect = args.pop("collect_pins")
    remote_only = args.pop("remote_only")
    first_ref = args.pop("first_ref")
    base_ref = args.pop("base_ref")
    observed_base_sha = args.pop("observed_base_sha")
    attest = args.pop("attest_continuity")
    pins = ("receipt_sha256", "reflog_sha256", "lock_inode", "receipt_inode", "receipt_ctime_ns")
    try:
        _require(first_ref or base_ref is None, "base_ref_requires_first_ref_mode")
        _require(first_ref or observed_base_sha is None, "observed_base_requires_first_ref_mode")
        if first_ref:
            _require(args.pop("journal_root") is None, "first_ref_disallows_journal_root")
            _require(all(args[name] is None for name in pins), "mixed_pin_modes")
            _require(not attest, "first_ref_cannot_attest_continuity")
            _require(base_ref is not None, "base_ref_required")
            for name in pins:
                args.pop(name)
            result = observe_first_ref_absence(**args, base_ref=base_ref, observed_base_sha=observed_base_sha)
        elif remote_only:
            _require(args.pop("journal_root") is None, "remote_only_disallows_journal_root")
            _require(all(args[name] is None for name in pins), "mixed_pin_modes")
            for name in pins:
                args.pop(name)
            result = observe_remote_only(**args, attest_continuity=attest)
        elif collect:
            _require(args["journal_root"] is not None, "journal_root_required")
            _require(all(args[name] is None for name in pins), "mixed_pin_modes")
            for name in pins:
                args.pop(name)
            result = collect_and_observe(**args, attest_continuity=attest)
        else:
            _require(args["journal_root"] is not None, "journal_root_required")
            _require(all(args[name] is not None for name in pins), "explicit_pins_required")
            _require(not attest, "continuity_flag_requires_collection")
            result = observe(**args)
    except (OSError, ValueError, UnicodeError, subprocess.SubprocessError) as exc:
        # Never print raw Git stderr, journal contents or host paths.
        reason = str(exc) if isinstance(exc, RecoveryRefused) else "evidence_unavailable_or_contended"
        print(json.dumps({"state": "refused", "reason": reason, "authorizes_mutation": False}))
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
