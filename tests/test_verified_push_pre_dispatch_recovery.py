from __future__ import annotations

import fcntl
import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

from scripts import verified_push_pre_dispatch_recovery as recovery

KEY = "test-pre-dispatch-0001"
HEAD = "a" * 40
BRANCH = "fix/fixture"


def _git(repo: Path, *args: str, data: bytes = b"") -> str:
    return subprocess.run(
        ["git", "--git-dir=" + str(repo), *args],
        input=data, capture_output=True, check=True,
        env={**os.environ, "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "test@example.invalid",
             "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "test@example.invalid"},
    ).stdout.decode().strip()


@pytest.fixture
def incident(tmp_path, monkeypatch):
    repo = tmp_path / "server.git"
    _git(repo, "init", "--bare", "-q")
    blob = _git(repo, "hash-object", "-w", "--stdin", data=b"verified writer fixture\n")
    tree = _git(repo, "mktree", data=f"100644 blob {blob}\twriter.py\n".encode())
    previous = _git(repo, "commit-tree", tree, "-m", "original")
    _git(repo, "update-ref", "--create-reflog", "refs/heads/" + BRANCH, previous)
    monkeypatch.setattr(recovery, "_WRITER_BLOBS", {"writer.py": blob})
    root = tmp_path / "journal"
    root.mkdir(mode=0o700)
    name = hashlib.sha256(json.dumps(KEY, separators=(",", ":")).encode()).hexdigest()
    receipt = root / (name + ".json")
    lock = root / (name + ".lock")
    lock.touch(mode=0o600)
    contract = ["candidate-fixture", repo.parent.name, "server", BRANCH, previous, HEAD,
                ["writer.py"], ["uv run pytest"]]
    contract_json = json.dumps(contract, sort_keys=True, separators=(",", ":"))
    contract_sha256 = hashlib.sha256(contract_json.encode()).hexdigest()
    record = {
        "version": 1, "actor": "c" * 64, "contract_sha256": contract_sha256,
        "expected_head_sha": HEAD, "phase": "started", "audit_intent_id": None, "terminal": None,
    }
    receipt.write_text(json.dumps(record))
    receipt.chmod(0o600)
    reflog = repo / "logs" / "refs" / "heads" / BRANCH
    args = dict(
        journal_root=root, repo=repo, operation_key=KEY, head=HEAD,
        contract_json=contract_json, receipt_sha256=hashlib.sha256(receipt.read_bytes()).hexdigest(),
        previous=previous, branch=BRANCH, reflog_sha256=hashlib.sha256(reflog.read_bytes()).hexdigest(),
        writer_build=previous, observed_build=previous, lock_inode=lock.stat().st_ino,
        receipt_inode=receipt.stat().st_ino, receipt_ctime_ns=receipt.stat().st_ctime_ns,
    )
    return args, receipt, lock, reflog, record


def test_recovery_evidence_is_read_only_and_has_no_replay_authority(incident):
    args, receipt, lock, reflog, _ = incident
    before = [(p.stat().st_ino, p.read_bytes()) for p in (receipt, lock, reflog)]
    result = recovery.observe(**args)
    assert result["state"] == "pre_dispatch_recovery_evidence_verified"
    assert result["original_receipt_state"] == "started"
    assert result["original_terminal_receipt"] is False
    assert result["authorizes_mutation"] is False
    assert result["replay_allowed"] is False
    assert result["ref_updates"] == 1
    assert result["expected_object_absent"] is True
    assert [(p.stat().st_ino, p.read_bytes()) for p in (receipt, lock, reflog)] == before


@pytest.mark.parametrize("damage", ["dispatching", "terminal", "contract", "hash", "mode", "reflog",
                                    "gap", "remote", "writer", "present", "missing_lock", "symlink",
                                    "wrong_ref", "wrong_repository", "inode"])
def test_recovery_refuses_incomplete_or_changed_evidence(incident, damage):
    args, receipt, lock, reflog, record = incident
    if damage in {"dispatching", "terminal"}:
        record["phase"] = damage
        if damage == "dispatching":
            record["audit_intent_id"] = "d" * 32
        else:
            record["terminal"] = {"ok": False}
        receipt.write_text(json.dumps(record))
        args["receipt_sha256"] = hashlib.sha256(receipt.read_bytes()).hexdigest()
        args["receipt_ctime_ns"] = receipt.stat().st_ctime_ns
    elif damage == "contract":
        contract = json.loads(args["contract_json"])
        contract[7] = ["uv run pytest changed"]
        args["contract_json"] = json.dumps(contract)
    elif damage == "hash":
        args["receipt_sha256"] = "e" * 64
    elif damage == "mode":
        receipt.chmod(0o644)
    elif damage == "reflog":
        args["reflog_sha256"] = "e" * 64
    elif damage == "gap":
        previous = args["previous"]
        reflog.write_bytes(reflog.read_bytes() + f"{HEAD} {previous} invalid\n".encode())
        args["reflog_sha256"] = hashlib.sha256(reflog.read_bytes()).hexdigest()
    elif damage == "remote":
        new = _git(args["repo"], "commit-tree", _git(args["repo"], "rev-parse",
                   args["previous"] + "^{tree}"), "-p", args["previous"], "-m", "new")
        _git(args["repo"], "update-ref", "refs/heads/" + BRANCH, new)
    elif damage == "writer":
        args["writer_build"] = HEAD
    elif damage == "present":
        oid = _git(args["repo"], "hash-object", "-w", "--stdin", data=b"new object")
        record["expected_head_sha"] = oid
        contract = json.loads(args["contract_json"])
        contract[5] = oid
        args["contract_json"] = json.dumps(contract, sort_keys=True, separators=(",", ":"))
        record["contract_sha256"] = hashlib.sha256(args["contract_json"].encode()).hexdigest()
        receipt.write_text(json.dumps(record))
        args["head"] = oid
        args["receipt_sha256"] = hashlib.sha256(receipt.read_bytes()).hexdigest()
        args["receipt_ctime_ns"] = receipt.stat().st_ctime_ns
    elif damage == "wrong_ref":
        args["branch"] = "fix/foreign"
    elif damage == "wrong_repository":
        contract = json.loads(args["contract_json"])
        contract[2] = "foreign"
        args["contract_json"] = json.dumps(contract)
    elif damage == "inode":
        args["receipt_inode"] += 1
    elif damage == "missing_lock":
        lock.unlink()
    elif damage == "symlink":
        outside = receipt.with_suffix(".outside")
        receipt.rename(outside)
        receipt.symlink_to(outside)
    with pytest.raises((recovery.RecoveryRefused, OSError, subprocess.SubprocessError)):
        recovery.observe(**args)


def test_recovery_refuses_live_writer_and_does_not_create_new_lock(incident):
    args, receipt, lock, _, _ = incident
    before = receipt.read_bytes()
    with lock.open("rb") as active:
        fcntl.flock(active.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            recovery.observe(**args)
    assert receipt.read_bytes() == before
    lock.unlink()
    with pytest.raises(FileNotFoundError):
        recovery.observe(**args)
    assert not lock.exists()
