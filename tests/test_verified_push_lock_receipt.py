"""Exercise the real receipt parser and operation lock without remote Git effects."""
from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from app import gitea_verified_push_journal as journal
from app.gitea_workflow_dispatch import digest

KEY = "lock-observation-regression"
ACTOR = "a" * 64
HEAD = "b" * 40
CONTRACT = ["exact", HEAD]


def _args(root: Path, invoke: Any, **overrides: Any) -> dict[str, Any]:
    return {
        "root": root,
        "operation_key": KEY,
        "actor": ACTOR,
        "contract": CONTRACT,
        "expected_head_sha": HEAD,
        "receipt_only": False,
        "invoke": invoke,
        **overrides,
    }


def _no_authority(view: dict[str, Any]) -> None:
    assert view["authorizes_mutation"] is False
    assert view["replay_allowed"] is False
    assert view["current_remote_state_verified"] is False


@pytest.mark.parametrize("dispatching", [False, True])
def test_receipt_observes_writer_without_changing_replay_fence(tmp_path, dispatching):
    async def scenario():
        root = tmp_path / "journal"
        entered = asyncio.Event()
        calls = 0

        async def invoke(before_dispatch):
            nonlocal calls
            calls += 1
            if dispatching:
                before_dispatch("c" * 32)
            entered.set()
            await asyncio.Event().wait()
            raise AssertionError("must be cancelled")

        args = _args(root, invoke)
        task = asyncio.create_task(journal.verified_push_with_receipt(**args))
        receipt = root / (digest(KEY) + ".json")
        try:
            await asyncio.wait_for(entered.wait(), 5)
            saved = receipt.read_bytes()
            view = await journal.verified_push_with_receipt(**{**args, "receipt_only": True})
            assert view["state"] == ("dispatching" if dispatching else "started")
            assert view["operation_lock_observation"] == {
                "state": "held",
                "scope": "local_exclusive_writer_lock_inode",
                "atomic_with_receipt": False,
            }
            _no_authority(view)
            if dispatching:
                assert "pre_dispatch_evidence" not in view
            else:
                assert view["pre_dispatch_evidence"]["state"] == "unavailable"
            with pytest.raises(journal.PushJournalError) as busy:
                await journal.verified_push_with_receipt(**args)
            assert busy.value.code == "OPERATION_BUSY"
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        after = await journal.verified_push_with_receipt(**{**args, "receipt_only": True})
        if dispatching:
            assert after["state"] == "dispatching"
            assert after["operation_lock_observation"]["state"] == "not_held"
            assert after["terminal_observation"] is False
            assert receipt.read_bytes() == saved
        else:
            assert after["state"] == "terminal"
            assert after["terminal_observation"] is True
            assert after["error_code"] == "CANCELLED_BEFORE_DISPATCH"
            assert after["mutation_started"] is False
            assert after["mutation_occurred"] is False
            assert after["audit_intent_id"] is None
            assert "operation_lock_observation" not in after
        _no_authority(after)
        with pytest.raises(journal.PushJournalError) as replay:
            await journal.verified_push_with_receipt(**args)
        assert replay.value.code == "OPERATION_KEY_ALREADY_USED"
        assert calls == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("terminal", [False, True])
def test_receipt_binding_precedes_lock_observation(tmp_path, monkeypatch, terminal):
    async def scenario():
        root = tmp_path / "journal"

        async def invoke(before_dispatch):
            before_dispatch("c" * 32)
            if not terminal:
                raise asyncio.CancelledError
            return {"ok": True, "result": {"outcome": "completed", "remote_observed_sha": HEAD}}

        args = _args(root, invoke)
        if terminal:
            await journal.verified_push_with_receipt(**args)
        else:
            with pytest.raises(asyncio.CancelledError):
                await journal.verified_push_with_receipt(**args)

        def must_not_observe(*_args):
            pytest.fail("unauthorized or terminal receipt probed the lock")

        monkeypatch.setattr(journal, "observe_operation_lock", must_not_observe)
        for overrides, code in [
            ({"actor": "d" * 64}, "AUTH_ERROR"),
            ({"contract": ["different"]}, "OPERATION_KEY_CONFLICT"),
        ]:
            with pytest.raises(journal.PushJournalError) as denied:
                await journal.verified_push_with_receipt(**{**args, **overrides, "receipt_only": True})
            assert denied.value.code == code
        if terminal:
            view = await journal.verified_push_with_receipt(**{**args, "receipt_only": True})
            assert view["state"] == "terminal"
            assert "operation_lock_observation" not in view
            _no_authority(view)

    asyncio.run(scenario())


@pytest.mark.parametrize("unsafe", ["missing", "symlink", "public_mode"])
def test_unavailable_lock_does_not_repair_or_authorize(tmp_path, unsafe):
    async def scenario():
        root = tmp_path / "journal"

        async def invoke(_before_dispatch):
            # Simulate interruption without cooperative cancellation handling.
            raise SystemExit

        args = _args(root, invoke)
        with pytest.raises(SystemExit):
            await journal.verified_push_with_receipt(**args)
        receipt = root / (digest(KEY) + ".json")
        lock = root / (digest(KEY) + ".lock")
        saved = receipt.read_bytes()
        if unsafe == "public_mode":
            lock.chmod(0o644)
        else:
            lock.unlink()
            if unsafe == "symlink":
                lock.symlink_to(receipt)
        view = await journal.verified_push_with_receipt(**{**args, "receipt_only": True})
        assert view["state"] == "started"
        assert view["operation_lock_observation"]["state"] == "unavailable"
        assert view["pre_dispatch_evidence"]["state"] == "unavailable"
        _no_authority(view)
        assert receipt.read_bytes() == saved
        if unsafe == "missing":
            assert not lock.exists()
        elif unsafe == "symlink":
            assert lock.is_symlink()
        else:
            assert lock.stat().st_mode & 0o777 == 0o644

    asyncio.run(scenario())


def test_missing_receipt_does_not_create_lock_or_journal(tmp_path):
    async def never_invoke(_before_dispatch):
        pytest.fail("read-only receipt attempted a mutation")

    root = tmp_path / "journal"
    view = asyncio.run(journal.verified_push_with_receipt(**_args(root, never_invoke, receipt_only=True)))
    assert view["state"] == "not_found"
    assert "operation_lock_observation" not in view
    assert "pre_dispatch_evidence" not in view
    _no_authority(view)
    assert not root.exists()


@pytest.mark.parametrize(
    "diagnostic",
    [
        {"kind": "private-token"},
        {"kind": "timeout", "stderr": "private-token"},
        {"kind": "nonzero_exit", "exit_code": True},
        {"kind": "nonzero_exit", "exit_code": 0},
        {"kind": "nonzero_exit", "exit_code": 256},
        {"kind": ["timeout"]},
        {"kind": "os_error", "exit_code": 128},
    ],
)
def test_unknown_receipt_omits_unsafe_diagnostics_and_refuses_tampered_record(tmp_path, diagnostic):
    import json

    async def scenario():
        root = tmp_path / "journal"
        calls = 0

        async def invoke(before_dispatch):
            nonlocal calls
            calls += 1
            before_dispatch("c" * 32)
            return {
                "ok": False,
                "error": {
                    "code": "MUTATION_OUTCOME_UNKNOWN",
                    "details": {
                        "mutation_started": True,
                        "mutation_occurred": None,
                        "transport_failure": diagnostic,
                    },
                },
            }

        args = _args(root, invoke)
        await journal.verified_push_with_receipt(**args)
        receipt = root / (digest(KEY) + ".json")
        view = await journal.verified_push_with_receipt(**{**args, "receipt_only": True})
        assert view["state"] == "terminal"
        assert "transport_failure" not in view
        assert "private-token" not in receipt.read_text(encoding="utf-8")
        _no_authority(view)
        # Simulate a malformed durable observation. No repair, retry or read
        # of arbitrary diagnostic bytes is permitted.
        record = json.loads(receipt.read_text(encoding="utf-8"))
        record["terminal"]["transport_failure"] = diagnostic
        receipt.write_text(json.dumps(record), encoding="utf-8")
        saved = receipt.read_bytes()
        for receipt_only in (True, False):
            with pytest.raises(journal.PushJournalError) as denied:
                await journal.verified_push_with_receipt(**{**args, "receipt_only": receipt_only})
            assert denied.value.code == "RECEIPT_UNAVAILABLE"
            assert "private-token" not in str(denied.value)
        assert calls == 1
        assert receipt.read_bytes() == saved

    asyncio.run(scenario())

@pytest.mark.parametrize("failure", ["dispatch_callback", "terminal_save"])
def test_cancellation_receipt_persistence_failure_keeps_unknown_fence(tmp_path, monkeypatch, failure):
    async def scenario():
        root = tmp_path / "journal"
        original_save = journal.save_receipt

        def save(path, record):
            if record["phase"] != "started":
                raise OSError("injected journal persistence failure")
            original_save(path, record)

        monkeypatch.setattr(journal, "save_receipt", save)

        async def invoke(before_dispatch):
            if failure == "dispatch_callback":
                with pytest.raises(OSError):
                    before_dispatch("c" * 32)
            raise asyncio.CancelledError

        args = _args(root, invoke)
        with pytest.raises(asyncio.CancelledError):
            await journal.verified_push_with_receipt(**args)
        view = await journal.verified_push_with_receipt(**{**args, "receipt_only": True})
        assert view["state"] == "started"
        assert view["terminal_observation"] is False
        _no_authority(view)
        with pytest.raises(journal.PushJournalError) as denied:
            await journal.verified_push_with_receipt(**args)
        assert denied.value.code == "OPERATION_KEY_ALREADY_USED"

    asyncio.run(scenario())


def _interrupted_receipt(tmp_path):
    root = tmp_path / "journal"

    async def interrupted(_before_dispatch):
        raise SystemExit

    args = _args(root, interrupted)
    with pytest.raises(SystemExit):
        asyncio.run(journal.verified_push_with_receipt(**args))
    return args, root / (digest(KEY) + ".json"), root / (digest(KEY) + ".lock")


def test_exact_started_snapshot_is_bound_read_only_and_lossless(tmp_path):
    args, receipt, lock = _interrupted_receipt(tmp_path)
    root = receipt.parent
    before = [(p.stat().st_ino, p.read_bytes()) for p in (receipt, lock)]
    view = asyncio.run(journal.verified_push_with_receipt(**{**args, "receipt_only": True}))
    evidence = view["pre_dispatch_evidence"]
    assert evidence == {
        "state": "locked_started_snapshot",
        "contract_sha256": digest(CONTRACT),
        "expected_head_sha": HEAD,
        "receipt_sha256": hashlib.sha256(receipt.read_bytes()).hexdigest(),
        "receipt_inode": str(receipt.stat().st_ino),
        "receipt_ctime_ns": str(receipt.stat().st_ctime_ns),
        "lock_inode": str(lock.stat().st_ino),
        "lock_ctime_ns": str(lock.stat().st_ctime_ns),
        "journal_inode": str(root.stat().st_ino),
        "journal_device": str(root.stat().st_dev),
        "atomic_with_receipt": True,
        "authorizes_mutation": False,
        "replay_allowed": False,
        "current_remote_state_verified": False,
    }
    assert ACTOR not in json.dumps(evidence)
    _no_authority(view)
    _no_authority(evidence)
    assert [(p.stat().st_ino, p.read_bytes()) for p in (receipt, lock)] == before
    with lock.open("rb") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    with pytest.raises(journal.PushJournalError) as replay:
        asyncio.run(journal.verified_push_with_receipt(**args))
    assert replay.value.code == "OPERATION_KEY_ALREADY_USED"


@pytest.mark.parametrize("overrides,code", [
    ({"actor": "d" * 64}, "AUTH_ERROR"),
    ({"contract": ["different"]}, "OPERATION_KEY_CONFLICT"),
])
def test_started_snapshot_never_runs_for_wrong_binding(tmp_path, monkeypatch, overrides, code):
    args, _, _ = _interrupted_receipt(tmp_path)

    def never_observe(*_args):
        pytest.fail("unauthorized caller reached private evidence reader")

    monkeypatch.setattr(journal, "_pre_dispatch_snapshot", never_observe)
    with pytest.raises(journal.PushJournalError) as denied:
        asyncio.run(journal.verified_push_with_receipt(**{
            **args, **overrides, "receipt_only": True,
        }))
    assert denied.value.code == code


@pytest.mark.parametrize("damage", ["receipt", "lock", "directory", "phase", "bool_version"])
def test_locked_snapshot_refuses_raced_evidence(tmp_path, monkeypatch, damage):
    args, receipt, lock = _interrupted_receipt(tmp_path)
    root = receipt.parent
    original = fcntl.flock

    def change_after_lock(fd, flags):
        original(fd, flags)
        if not flags & fcntl.LOCK_EX:
            return
        if damage == "receipt":
            # Replace after the descriptor read, before its final identity check.
            return
        if damage == "lock":
            lock.rename(lock.with_suffix(".old"))
            lock.touch(mode=0o600)
        elif damage == "directory":
            root.rename(root.with_name("old"))
            root.mkdir(mode=0o700)
            for name in (receipt.name, lock.name):
                target = root / name
                target.write_bytes((root.with_name("old") / name).read_bytes())
                target.chmod(0o600)
        else:
            record = json.loads(receipt.read_bytes())
            if damage == "phase":
                record.update(phase="dispatching", audit_intent_id="c" * 32)
            else:
                record["version"] = True
            receipt.write_text(json.dumps(record))

    monkeypatch.setattr(fcntl, "flock", change_after_lock)
    if damage == "receipt":
        original_read = journal.os.read
        changed = False

        def replace_after_read(fd, size):
            nonlocal changed
            data = original_read(fd, size)
            if data and not changed:
                changed = True
                saved = receipt.read_bytes()
                receipt.rename(receipt.with_suffix(".old"))
                receipt.write_bytes(saved)
                receipt.chmod(0o600)
            return data

        monkeypatch.setattr(journal.os, "read", replace_after_read)
    view = asyncio.run(journal.verified_push_with_receipt(**{**args, "receipt_only": True}))
    assert view["pre_dispatch_evidence"] == {
        "state": "unavailable", "authorizes_mutation": False, "replay_allowed": False,
    }
    _no_authority(view)
