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


def _git(repo: Path, args: list[str], data: bytes | None = None) -> bytes:
    result = subprocess.run(
        ["git", "--no-replace-objects", "--git-dir=" + str(repo),
         "-c", "core.commitGraph=false", *args],
        input=data, capture_output=True, check=True, timeout=15,
        env={"PATH": os.defpath, "LANG": "C", "GIT_CONFIG_NOSYSTEM": "1",
             "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_NO_LAZY_FETCH": "1",
             "GIT_TERMINAL_PROMPT": "0"},
    )
    _require(len(result.stdout) <= 65536, "git_output_budget_exhausted")
    return result.stdout.strip()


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
            _require(_git(repo, ["rev-parse", "--verify", ref]) == previous.encode(), "remote_ref_changed")
            rfd = os.open(repo / "logs" / "refs" / "heads", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                log, li = _read(rfd, branch, 65536)
                _require(hashlib.sha256(log).hexdigest() == reflog_sha256, "reflog_changed")
                count = _verify_reflog(log, previous, head)
                _require(_git(repo, ["cat-file", "--batch-check=%(objectname) %(objecttype)"],
                              (head + "\n").encode()) == (head + " missing").encode(),
                         "expected_object_present_or_unverifiable")
                _require(_git(repo, ["rev-parse", "--verify", ref]) == previous.encode(), "remote_ref_changed")
                _require(_identity(os.stat(branch, dir_fd=rfd, follow_symlinks=False)) == li,
                         "reflog_changed")
            finally:
                os.close(rfd)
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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("journal-root", "repo", "operation-key", "head", "contract-json", "receipt-sha256",
                 "previous", "branch", "reflog-sha256", "writer-build", "observed-build"):
        parser.add_argument("--" + name, required=True, type=Path if name in {"journal-root", "repo"} else str)
    parser.add_argument("--writer-repo", type=Path,
                        help="Canonical Gateway bare repository for cross-project evidence")
    for name in ("lock-inode", "receipt-inode", "receipt-ctime-ns"):
        parser.add_argument("--" + name, required=True, type=int)
    try:
        result = observe(**vars(parser.parse_args()))
    except (OSError, ValueError, UnicodeError, subprocess.SubprocessError) as exc:
        # Never print raw Git stderr, journal contents or host paths.
        reason = str(exc) if isinstance(exc, RecoveryRefused) else "evidence_unavailable_or_contended"
        print(json.dumps({"state": "refused", "reason": reason, "authorizes_mutation": False}))
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
