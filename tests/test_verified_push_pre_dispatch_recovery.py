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
    repo = tmp_path / "agent-ssh-gateway.git"
    _git(repo, "init", "--bare", "-q")
    blob = _git(repo, "hash-object", "-w", "--stdin", data=b"verified writer fixture\n")
    tree = _git(repo, "mktree", data=f"100644 blob {blob}\twriter.py\n".encode())
    previous = _git(repo, "commit-tree", tree, "-m", "original")
    _git(repo, "update-ref", "--create-reflog", "refs/heads/" + BRANCH, previous)
    monkeypatch.setattr(recovery, "_WRITER_PROTOCOLS", ({"writer.py": blob},))
    root = tmp_path / "journal"
    root.mkdir(mode=0o700)
    name = hashlib.sha256(json.dumps(KEY, separators=(",", ":")).encode()).hexdigest()
    receipt = root / (name + ".json")
    lock = root / (name + ".lock")
    lock.touch(mode=0o600)
    contract = ["candidate-fixture", repo.parent.name, "agent-ssh-gateway", BRANCH, previous, HEAD,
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
    assert result["writer_reference_separate"] is False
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


@pytest.fixture
def cross_repository_incident(incident):
    args, receipt, lock, _, record = incident
    # Both repositories belong to the same authoritative Gitea storage root.
    # The target does not contain the Gateway writer commit or its blobs.
    writer = args["repo"]
    target = writer.with_name("consumer.git")
    _git(target, "init", "--bare", "-q")
    blob = _git(target, "hash-object", "-w", "--stdin", data=b"consumer source\n")
    tree = _git(target, "mktree", data=f"100644 blob {blob}\tconsumer.py\n".encode())
    previous = _git(target, "commit-tree", tree, "-m", "consumer original")
    _git(target, "update-ref", "--create-reflog", "refs/heads/" + BRANCH, previous)
    contract = json.loads(args["contract_json"])
    contract[2] = "consumer"
    contract[4] = previous
    args["contract_json"] = json.dumps(contract, sort_keys=True, separators=(",", ":"))
    record["contract_sha256"] = hashlib.sha256(args["contract_json"].encode()).hexdigest()
    receipt.write_text(json.dumps(record))
    reflog = target / "logs" / "refs" / "heads" / BRANCH
    args.update(
        repo=target, writer_repo=writer, previous=previous,
        receipt_sha256=hashlib.sha256(receipt.read_bytes()).hexdigest(),
        receipt_ctime_ns=receipt.stat().st_ctime_ns,
        reflog_sha256=hashlib.sha256(reflog.read_bytes()).hexdigest(),
    )
    return args, receipt, lock, reflog


def test_cross_repository_recovery_uses_independent_writer_reference(cross_repository_incident):
    args, receipt, lock, reflog = cross_repository_incident
    before = [(p.stat().st_ino, p.read_bytes()) for p in (receipt, lock, reflog)]
    result = recovery.observe(**args)
    assert result["state"] == "pre_dispatch_recovery_evidence_verified"
    assert result["writer_reference_separate"] is True
    assert result["observed_remote_sha"] == args["previous"]
    assert result["writer_build"] != args["previous"]
    assert result["expected_object_absent"] is True
    assert result["authorizes_mutation"] is False
    assert result["replay_allowed"] is False
    assert [(p.stat().st_ino, p.read_bytes()) for p in (receipt, lock, reflog)] == before


@pytest.mark.parametrize("present_in_target", [False, True])
def test_cross_repository_object_absence_is_target_scoped(cross_repository_incident, present_in_target):
    args, receipt, _, _ = cross_repository_incident
    # The writer commit exists in Gateway. Its presence there is irrelevant
    # to whether the target repository received the expected object.
    if present_in_target:
        tree = _git(args["repo"], "rev-parse", args["previous"] + "^{tree}")
        head = _git(args["repo"], "commit-tree", tree, "-p", args["previous"], "-m", "unreferenced")
    else:
        head = args["writer_build"]
    contract = json.loads(args["contract_json"])
    contract[5] = head
    args["contract_json"] = json.dumps(contract, sort_keys=True, separators=(",", ":"))
    record = json.loads(receipt.read_text())
    record["expected_head_sha"] = head
    record["contract_sha256"] = hashlib.sha256(args["contract_json"].encode()).hexdigest()
    receipt.write_text(json.dumps(record))
    args.update(
        head=head, receipt_sha256=hashlib.sha256(receipt.read_bytes()).hexdigest(),
        receipt_ctime_ns=receipt.stat().st_ctime_ns,
    )
    if present_in_target:
        with pytest.raises(recovery.RecoveryRefused, match="expected_object_present_or_unverifiable"):
            recovery.observe(**args)
    else:
        result = recovery.observe(**args)
        assert result["expected_object_absent"] is True
        assert result["authorizes_mutation"] is False
        assert result["replay_allowed"] is False


@pytest.mark.parametrize("damage", [
    "missing", "target", "foreign_root", "symlink", "writer", "target_ref", "target_shallow",
])
def test_cross_repository_recovery_refuses_wrong_reference(cross_repository_incident, damage):
    args, receipt, lock, reflog = cross_repository_incident
    if damage == "missing":
        args.pop("writer_repo")
    elif damage == "target":
        args["writer_repo"] = args["repo"]
    elif damage == "foreign_root":
        other = args["repo"].parent / "other-root"
        other.mkdir()
        wrong = other / "agent-ssh-gateway.git"
        args["writer_repo"].rename(wrong)
        args["writer_repo"] = wrong
    elif damage == "symlink":
        writer = args["writer_repo"]
        real = writer.with_name("aliased.git")
        writer.rename(real)
        writer.symlink_to(real, target_is_directory=True)
    elif damage == "writer":
        args["writer_build"] = args["previous"]
    elif damage == "target_ref":
        _git(args["repo"], "update-ref", "-d", "refs/heads/" + BRANCH)
    elif damage == "target_shallow":
        (args["repo"] / "shallow").write_text(args["previous"] + "\n")
    with pytest.raises((recovery.RecoveryRefused, OSError, subprocess.SubprocessError)):
        recovery.observe(**args)


@pytest.mark.parametrize("layout", ["old_to_new", "new_to_new", "mixed", "unknown"])
def test_writer_qualification_requires_reviewed_complete_blob_tuple(tmp_path, monkeypatch, layout):
    repo = tmp_path / "agent-ssh-gateway.git"
    _git(repo, "init", "--bare", "-q")

    def snapshot(journal, adapter):
        contents = {"journal.py": journal, "dispatch.py": b"dispatch", "adapter.py": adapter}
        blobs = {
            path: _git(repo, "hash-object", "-w", "--stdin", data=body)
            for path, body in contents.items()
        }
        tree = _git(repo, "mktree", data="".join(
            f"100644 blob {oid}\t{path}\n" for path, oid in sorted(blobs.items())
        ).encode())
        return _git(repo, "commit-tree", tree, "-m", "writer snapshot"), blobs

    old, old_blobs = snapshot(b"original journal", b"original adapter")
    new, new_blobs = snapshot(b"new journal", b"new adapter")
    mixed, _ = snapshot(b"original journal", b"new adapter")
    unknown, _ = snapshot(b"unreviewed journal", b"new adapter")
    monkeypatch.setattr(recovery, "_WRITER_PROTOCOLS", (old_blobs, new_blobs))
    writer, observed = {
        "old_to_new": (old, new), "new_to_new": (new, new),
        "mixed": (old, mixed), "unknown": (unknown, new),
    }[layout]
    if layout in {"mixed", "unknown"}:
        with pytest.raises(recovery.RecoveryRefused, match="writer_protocol_not_qualified"):
            recovery._verify_writer(repo, writer, observed)
    else:
        recovery._verify_writer(repo, writer, observed)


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


def _collection_args(args):
    pins = {"receipt_sha256", "reflog_sha256", "lock_inode", "receipt_inode", "receipt_ctime_ns"}
    return {key: value for key, value in args.items() if key not in pins}


def test_operator_collection_cross_repository_matches_pinned_observation(cross_repository_incident):
    args, receipt, lock, reflog = cross_repository_incident
    before = [(p.stat().st_ino, p.read_bytes()) for p in (receipt, lock, reflog)]
    pinned = recovery.observe(**args)
    result = recovery.collect_and_observe(**_collection_args(args), attest_continuity=True)
    assert result["pin_source"] == "operator_local_collection"
    assert result["operator_continuity_attested"] is True
    assert result["receipt_ctime_ns"] == str(receipt.stat().st_ctime_ns)
    for field in ("state", "operation_key", "contract_sha256", "receipt_sha256",
                  "reflog_sha256", "expected_head_sha", "observed_remote_sha",
                  "writer_reference_separate", "expected_object_absent"):
        assert result[field] == pinned[field]
    assert result["authorizes_mutation"] is False
    assert result["replay_allowed"] is False
    assert [(p.stat().st_ino, p.read_bytes()) for p in (receipt, lock, reflog)] == before


@pytest.mark.parametrize("damage", ["no_ack", "bad_key", "bad_sha", "bad_branch", "wrong_contract",
                                    "dispatching", "missing_lock", "busy", "bad_reflog"])
def test_operator_collection_preserves_fail_closed_contract(cross_repository_incident, damage):
    args, receipt, lock, reflog = cross_repository_incident
    call = {**_collection_args(args), "attest_continuity": True}
    active = None
    if damage == "no_ack":
        call["attest_continuity"] = False
    elif damage == "bad_key":
        call["operation_key"] = "../foreign"
    elif damage == "bad_sha":
        call["writer_build"] = "--help"
    elif damage == "bad_branch":
        call["branch"] = "../foreign"
    elif damage == "wrong_contract":
        call["contract_json"] = "[]"
    elif damage == "dispatching":
        record = json.loads(receipt.read_bytes())
        record.update(phase="dispatching", audit_intent_id="d" * 32)
        receipt.write_text(json.dumps(record))
    elif damage == "missing_lock":
        lock.unlink()
    elif damage == "busy":
        active = lock.open("rb")
        fcntl.flock(active.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    elif damage == "bad_reflog":
        reflog.write_bytes(b"truncated")
    saved = receipt.read_bytes()
    try:
        with pytest.raises((recovery.RecoveryRefused, OSError, subprocess.SubprocessError)):
            recovery.collect_and_observe(**call)
    finally:
        if active is not None:
            active.close()
    assert receipt.read_bytes() == saved
    if damage == "missing_lock":
        assert not lock.exists()


@pytest.mark.parametrize("damage", ["receipt", "reflog", "lock"])
def test_operator_collection_rejects_changes_between_pin_and_observer(
    cross_repository_incident, monkeypatch, damage,
):
    args, receipt, lock, reflog = cross_repository_incident
    actual = recovery.observe

    def change_then_observe(**kwargs):
        if damage == "receipt":
            receipt.write_bytes(receipt.read_bytes() + b"\n")
        elif damage == "reflog":
            reflog.write_bytes(reflog.read_bytes() + b"\n")
        else:
            lock.rename(lock.with_suffix(".old"))
            lock.touch(mode=0o600)
        return actual(**kwargs)

    monkeypatch.setattr(recovery, "observe", change_then_observe)
    with pytest.raises(recovery.RecoveryRefused):
        recovery.collect_and_observe(**_collection_args(args), attest_continuity=True)


def _remote_args(args):
    return {key: value for key, value in _collection_args(args).items()
            if key != "journal_root"}


def test_split_evidence_never_needs_private_journal_access(cross_repository_incident):
    import asyncio

    from app import gitea_verified_push_journal as journal

    args, receipt, lock, reflog = cross_repository_incident

    async def never_invoke(_before_dispatch):
        pytest.fail("read-only recovery evidence started a mutation")

    record = json.loads(receipt.read_bytes())
    request = {
        "root": args["journal_root"], "operation_key": args["operation_key"],
        "actor": record["actor"], "contract": json.loads(args["contract_json"]),
        "expected_head_sha": args["head"], "receipt_only": True, "invoke": never_invoke,
    }
    before = asyncio.run(journal.verified_push_with_receipt(**request))["pre_dispatch_evidence"]
    assert before["state"] == "locked_started_snapshot"
    # The Gitea operator does not have the journal mounted at all.
    root = args["journal_root"]
    hidden = root.with_name("unmounted-journal")
    root.rename(hidden)
    try:
        remote = recovery.observe_remote_only(**_remote_args(args), attest_continuity=True)
    finally:
        hidden.rename(root)
    after = asyncio.run(journal.verified_push_with_receipt(**request))["pre_dispatch_evidence"]
    assert before == after
    assert remote["state"] == "remote_pre_dispatch_evidence_verified"
    assert remote["journal_evidence_verified"] is False
    assert remote["contract_sha256"] == before["contract_sha256"]
    assert remote["expected_head_sha"] == before["expected_head_sha"]
    assert remote["reflog_sha256"] == hashlib.sha256(reflog.read_bytes()).hexdigest()
    assert remote["expected_object_absent"] is True
    assert not remote["authorizes_mutation"] and not remote["replay_allowed"]
    assert not before["authorizes_mutation"] and not after["replay_allowed"]
    assert receipt.exists() and lock.exists()


@pytest.mark.parametrize("damage", ["no_ack", "changed_ref", "present", "missing_log", "symlink_log"])
def test_remote_only_rejects_unqualified_git_evidence(cross_repository_incident, damage):
    args, _, _, reflog = cross_repository_incident
    call = {**_remote_args(args), "attest_continuity": True}
    if damage == "no_ack":
        call["attest_continuity"] = False
    elif damage == "changed_ref":
        _git(args["repo"], "update-ref", "-d", "refs/heads/" + args["branch"])
    elif damage == "present":
        oid = _git(args["repo"], "hash-object", "-w", "--stdin", data=b"present target")
        call["head"] = oid
        contract = json.loads(call["contract_json"])
        contract[5] = oid
        call["contract_json"] = json.dumps(contract)
    elif damage == "missing_log":
        reflog.unlink()
    elif damage == "symlink_log":
        alias = reflog.with_suffix(".original")
        reflog.rename(alias)
        reflog.symlink_to(alias)
    with pytest.raises((recovery.RecoveryRefused, OSError, subprocess.SubprocessError)):
        recovery.observe_remote_only(**call)


@pytest.mark.parametrize("mode", ["explicit", "collect", "remote", "mixed", "no_ack"])
def test_operator_cli_modes_are_explicit_and_never_grant_replay(
    cross_repository_incident, monkeypatch, capsys, mode,
):
    args, _, _, _ = cross_repository_incident
    if mode == "explicit":
        values = args
        flags = []
    elif mode == "remote":
        values = _remote_args(args)
        flags = ["--remote-only", "--attest-continuity"]
    else:
        values = _collection_args(args)
        flags = ["--collect-pins"]
        if mode != "no_ack":
            flags.append("--attest-continuity")
        if mode == "mixed":
            flags.extend(["--lock-inode", str(args["lock_inode"])])
    argv = ["verified_push_pre_dispatch_recovery.py", *flags]
    for key, value in values.items():
        argv.extend(["--" + key.replace("_", "-"), str(value)])
    monkeypatch.setattr("sys.argv", argv)
    status = recovery.main()
    payload = json.loads(capsys.readouterr().out)
    if mode in {"mixed", "no_ack"}:
        assert status == 2 and payload["state"] == "refused"
    else:
        assert status == 0
        assert payload["replay_allowed"] is False
        assert payload["state"] in {
            "pre_dispatch_recovery_evidence_verified", "remote_pre_dispatch_evidence_verified",
        }
    assert payload["authorizes_mutation"] is False


@pytest.fixture
def first_ref(incident):
    args, _, _, _, _ = incident
    repo = args["repo"]
    _git(repo, "update-ref", "refs/heads/master", args["previous"])
    _git(repo, "symbolic-ref", "HEAD", "refs/heads/master")
    _git(repo, "update-ref", "-d", "refs/heads/" + args["branch"])
    if _git(repo, "rev-parse", "--show-ref-format") != "files":
        pytest.skip("Git lacks explicit ref-storage format observation")
    return {
        **_remote_args(args),
        "base_ref": "refs/heads/master",
    }


def test_first_ref_absence_is_only_current_observation(first_ref):
    result = recovery.observe_first_ref_absence(**first_ref)
    assert result["state"] == "remote_first_ref_absence_observed"
    assert result["observed_remote_sha"] is None
    assert result["expected_base_sha"] == first_ref["previous"]
    assert result["expected_object_absent"] is True
    assert result["historical_continuity_attested"] is False
    assert result["journal_evidence_verified"] is False
    assert result["authorizes_mutation"] is False
    assert result["replay_allowed"] is False


@pytest.mark.parametrize("damage", [
    "loose_ref", "packed_ref", "object", "reflog", "alias", "ref_lock",
    "packed_lock", "head_lock", "base_drift", "default_drift", "contract",
    "writer", "unknown_format", "changed_snapshot",
])
def test_first_ref_observation_refuses_unsafe_or_changed_evidence(first_ref, monkeypatch, damage):
    args = first_ref
    repo = args["repo"]
    ref = "refs/heads/" + args["branch"]
    if damage in {"loose_ref", "packed_ref"}:
        _git(repo, "update-ref", ref, args["previous"])
        if damage == "packed_ref":
            _git(repo, "pack-refs", "--all")
    elif damage == "object":
        args["head"] = _git(repo, "hash-object", "-w", "--stdin", data=b"present")
        contract = json.loads(args["contract_json"])
        contract[5] = args["head"]
        args["contract_json"] = json.dumps(contract)
    elif damage == "reflog":
        log = repo / "logs" / ref
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("historical record")
    elif damage == "alias":
        parent = repo / "refs/heads/fix"
        parent.mkdir(exist_ok=True)
        real = parent.with_name("real")
        parent.rename(real)
        parent.symlink_to(real, target_is_directory=True)
    elif damage in {"ref_lock", "packed_lock", "head_lock"}:
        lock = repo / {"ref_lock": ref + ".lock", "packed_lock": "packed-refs.lock",
                       "head_lock": "HEAD.lock"}[damage]
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.touch()
    elif damage == "base_drift":
        new = _git(repo, "commit-tree", _git(repo, "rev-parse", args["previous"] + "^{tree}"),
                   "-p", args["previous"], "-m", "new")
        _git(repo, "update-ref", args["base_ref"], new)
    elif damage == "default_drift":
        _git(repo, "symbolic-ref", "HEAD", "refs/heads/another")
    elif damage == "contract":
        args["contract_json"] = "[]"
    elif damage == "writer":
        args["writer_build"] = args["head"]
    elif damage == "unknown_format":
        actual = recovery._git

        def unknown(repo, argv, data=None, **kwargs):
            if argv == ["rev-parse", "--show-ref-format"]:
                return b"reftable"
            return actual(repo, argv, data, **kwargs)

        monkeypatch.setattr(recovery, "_git", unknown)
    elif damage == "changed_snapshot":
        actual = recovery._first_ref_absence_path
        calls = 0

        def changed(repo, relative):
            nonlocal calls
            calls += 1
            if calls == 2:
                (repo / "HEAD.lock").touch()
            return actual(repo, relative)

        monkeypatch.setattr(recovery, "_first_ref_absence_path", changed)
    with pytest.raises((recovery.RecoveryRefused, OSError, subprocess.SubprocessError)):
        recovery.observe_first_ref_absence(**args)


def _advance_default(args, *, changed_path="unrelated.py", parent=True):
    repo = args["repo"]
    blob = _git(repo, "hash-object", "-w", "--stdin", data=b"new bytes\n")
    old_tree = _git(repo, "ls-tree", args["previous"])
    entries = [line for line in old_tree.splitlines() if not line.endswith("\t" + changed_path)]
    entries.append(f"100644 blob {blob}\t{changed_path}")
    tree = _git(repo, "mktree", data=("\n".join(entries) + "\n").encode())
    parents = ["-p", args["previous"]] if parent else []
    advanced = _git(repo, "commit-tree", tree, *parents, "-m", "advanced")
    _git(repo, "update-ref", args["base_ref"], advanced)
    return advanced


def test_first_ref_advanced_base_is_observation_not_recovery(first_ref):
    advanced = _advance_default(first_ref)
    result = recovery.observe_first_ref_absence(**first_ref, observed_base_sha=advanced)
    assert result["expected_base_sha"] == first_ref["previous"]
    assert result["observed_base_sha"] == advanced
    assert result["base_advanced"] is True
    assert result["scope_unchanged"] is True
    assert result["historical_continuity_attested"] is False
    assert result["authorizes_mutation"] is False
    assert result["replay_allowed"] is False


@pytest.mark.parametrize("damage", ["overlap", "diverged", "wrong_pin", "empty_scope",
                                    "pathspec", "ref_present", "reflog_present", "lock"])
def test_first_ref_advanced_base_refuses_unsafe_evidence(first_ref, damage):
    args = first_ref
    repo = args["repo"]
    advanced = _advance_default(args, changed_path="writer.py" if damage == "overlap"
                                else "unrelated.py", parent=damage != "diverged")
    if damage == "wrong_pin":
        advanced = args["previous"]
    elif damage in {"empty_scope", "pathspec"}:
        contract = json.loads(args["contract_json"])
        contract[6] = [] if damage == "empty_scope" else [":(glob)**"]
        args["contract_json"] = json.dumps(contract)
    elif damage == "ref_present":
        _git(repo, "update-ref", "refs/heads/" + args["branch"], args["previous"])
    elif damage in {"reflog_present", "lock"}:
        path = repo / (("logs/" if damage == "reflog_present" else "")
                       + "refs/heads/" + args["branch"] + (".lock" if damage == "lock" else ""))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    with pytest.raises((recovery.RecoveryRefused, OSError, subprocess.SubprocessError)):
        recovery.observe_first_ref_absence(**args, observed_base_sha=advanced)


@pytest.mark.parametrize("changed_path,scope", [
    (" leading.py", " leading.py"),
    ("parent", "parent/file.py"),
    ("writer.py", "writer.py/child"),
])
def test_advanced_base_literal_path_conflicts(first_ref, changed_path, scope):
    advanced = _advance_default(first_ref, changed_path=changed_path)
    contract = json.loads(first_ref["contract_json"])
    contract[6] = [scope]
    first_ref["contract_json"] = json.dumps(contract)
    with pytest.raises(recovery.RecoveryRefused, match="advanced_base_scope_changed"):
        recovery.observe_first_ref_absence(**first_ref, observed_base_sha=advanced)


def test_advanced_base_cli_explicit_pin_and_unchanged_original_contract(first_ref, monkeypatch, capsys):
    advanced = _advance_default(first_ref)
    argv = ["verified_push_pre_dispatch_recovery.py", "--first-ref", "--observed-base-sha", advanced]
    for key, value in first_ref.items():
        argv.extend(["--" + key.replace("_", "-"), str(value)])
    monkeypatch.setattr("sys.argv", argv)
    assert recovery.main() == 0
    payload = json.loads(capsys.readouterr().out)
    contract = json.loads(first_ref["contract_json"])
    assert payload["contract_sha256"] == hashlib.sha256(
        json.dumps(contract, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    assert payload["observed_base_sha"] == advanced
    assert payload["authorizes_mutation"] is False
    assert payload["replay_allowed"] is False
    monkeypatch.setattr("sys.argv", [*argv, "--attest-continuity"])
    assert recovery.main() == 2


@pytest.mark.parametrize("extra", [[], ["--attest-continuity"], ["--lock-inode", "1"]])
def test_first_ref_cli_does_not_accept_historical_attestation(first_ref, monkeypatch, capsys, extra):
    argv = ["verified_push_pre_dispatch_recovery.py", "--first-ref", *extra]
    for key, value in first_ref.items():
        argv.extend(["--" + key.replace("_", "-"), str(value)])
    monkeypatch.setattr("sys.argv", argv)
    status = recovery.main()
    payload = json.loads(capsys.readouterr().out)
    assert status == (2 if extra else 0)
    assert payload["authorizes_mutation"] is False
    if not extra:
        assert payload["replay_allowed"] is False
