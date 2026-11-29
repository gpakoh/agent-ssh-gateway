from __future__ import annotations

import json
import os
import select
import subprocess
import sys
from uuid import uuid4

import pytest

from examples.mcp_server import xloud_deploy_journal as journal_module
from examples.mcp_server.xloud_deploy_intent import IntentRejected
from examples.mcp_server.xloud_deploy_journal import JournalRejected, LinkedDeployJournal
from examples.mcp_server.xloud_linked_proof import ProofRejected
from tests.test_xloud_deploy_intent import fp, make_intent, make_observation


def lease(root):
    info = root.stat()
    return (info.st_dev, info.st_ino)


def open_journal(root):
    return LinkedDeployJournal(root, expected_root_identity=lease(root))


@pytest.fixture
def root(tmp_path):
    path = tmp_path / "journal"
    path.mkdir(mode=0o700)
    return path


def binding(intent):
    return {"expected_sha256": intent.intent_sha256, "expected_owner": intent.owner_fingerprint}


def claim(journal, intent):
    return journal.claim_dispatch(intent.canonical_bytes(), **binding(intent))


def observe(journal, intent):
    return journal.observe(intent.deployment_attempt_id, **binding(intent))


def next_intent(**overrides):
    return make_intent(**({"deployment_attempt_id": str(uuid4()), "confirmation_action_id": uuid4().hex,
                            "prior_lkg_sha256": "a" * 64} | overrides))


def frame(intent, obs):
    return (
        "status=accepted\n"
        f"deployment_attempt_id={intent.deployment_attempt_id}\nintent_sha256={intent.intent_sha256}\n"
        f"accepted_lkg_sha256={obs.accepted_lkg_sha256}\ncommitting_pending_sha256={'d' * 64}\n"
        f"source_revision={intent.source_revision}\nsite_image_id={intent.site_image_id}\n"
        f"intake_image_id={intent.intake_image_id}\nsite_container_id={obs.site_container_id}\n"
        f"intake_container_id={obs.intake_container_id}\nstability_seconds={obs.stability_seconds}\n"
    )


def accept(journal, intent, **overrides):
    obs = overrides.pop("observation", make_observation(intent))
    params = dict(observation=obs, stdout=frame(intent, obs), exit_code=0, truncated=False,
                  elapsed_seconds=91, **binding(intent))
    return journal.record_acceptance(intent.deployment_attempt_id, **(params | overrides))


def test_durable_dispatch_is_single_use_and_owner_bound(root):
    intent = make_intent()
    journal = open_journal(root)
    assert observe(journal, intent) is None
    claimed = claim(journal, intent)
    assert claimed.phase == "dispatching" and claimed.sequence == 1
    assert claimed.authorizes_mutation is False
    assert observe(open_journal(root), intent) == claimed
    record = root / (intent.deployment_attempt_id + ".json")
    before = record.read_bytes()
    assert record.stat().st_mode & 0o777 == 0o600
    for new in (intent, next_intent(confirmation_action_id=intent.confirmation_action_id), next_intent()):
        with pytest.raises(JournalRejected):
            claim(open_journal(root), new)
    for changes in ({"expected_owner": fp("9")}, {"expected_sha256": "9" * 64}):
        with pytest.raises(JournalRejected, match="binding mismatch"):
            journal.observe(intent.deployment_attempt_id, **(binding(intent) | changes))
    assert record.read_bytes() == before
    assert len(list(root.glob("*.json"))) == 1


def test_acceptance_releases_only_the_exact_next_generation(root):
    intent = make_intent()
    journal = open_journal(root)
    claim(journal, intent)
    accepted = accept(journal, intent, observation=make_observation(intent, observed_committing_pending_sha256="d" * 64))
    assert accepted.phase == "accepted" and accepted.accepted_lkg_sha256 == "a" * 64
    assert accepted.stdout_sha256 and accepted.authorizes_mutation is False
    assert observe(open_journal(root), intent) == accepted
    stored = (root / (intent.deployment_attempt_id + ".json")).read_bytes()
    assert b"status=accepted" not in stored and b"stdout_sha256" in stored
    for new in (intent, next_intent(confirmation_action_id=intent.confirmation_action_id),
                next_intent(prior_lkg_sha256="5" * 64), next_intent(prior_lkg_sha256="absent"),
                next_intent(daemon_fingerprint=fp("9")), next_intent(state_volume="other"),
                next_intent(state_volume_fingerprint=fp("9")), next_intent(directory_identity="123:999")):
        with pytest.raises(JournalRejected):
            claim(journal, new)
    with pytest.raises(JournalRejected):
        accept(journal, intent)
    with pytest.raises(JournalRejected):
        journal.mark_hold(intent.deployment_attempt_id, reason="cancelled", **binding(intent))
    second = next_intent()
    assert claim(open_journal(root), second).sequence == 2
    assert observe(journal, intent) == accepted
    with pytest.raises(JournalRejected):
        claim(journal, next_intent())


@pytest.mark.parametrize("reason", ["transport_unknown", "cancelled", "invalid_proof", "readback_unknown"])
def test_hold_never_reopens_dispatch(root, reason):
    intent = make_intent()
    journal = open_journal(root)
    claim(journal, intent)
    held = journal.mark_hold(intent.deployment_attempt_id, reason=reason, **binding(intent))
    assert held.phase == "hold" and not held.authorizes_mutation
    assert observe(open_journal(root), intent) == held
    for new in (intent, next_intent()):
        with pytest.raises(JournalRejected):
            claim(journal, new)
    with pytest.raises(JournalRejected):
        accept(journal, intent)


@pytest.mark.parametrize("change", ["wrong_hash", "wrong_owner", "wrong_lkg", "pending", "truncated", "exit", "elapsed", "stdout", "missing_pending", "unknown_reason"])
def test_invalid_claim_or_completion_does_not_change_receipt(root, change):
    intent = make_intent()
    journal = open_journal(root)
    for changes in ({"expected_owner": fp("9")}, {"expected_sha256": "9" * 64}):
        with pytest.raises(IntentRejected):
            journal.claim_dispatch(intent.canonical_bytes(), **(binding(intent) | changes))
    assert not list(root.glob("*.json"))
    claimed = claim(journal, intent)
    params = {
        "wrong_hash": {"expected_sha256": "9" * 64}, "wrong_owner": {"expected_owner": fp("9")},
        "wrong_lkg": {"observation": make_observation(intent, accepted_lkg_sha256=intent.prior_lkg_sha256)},
        "pending": {"observation": make_observation(intent, pending_absent=False)},
        "truncated": {"truncated": True}, "exit": {"exit_code": 1}, "elapsed": {"elapsed_seconds": 89},
        "stdout": {"stdout": "status=accepted\n"},
        "missing_pending": {"observation": make_observation(intent, observed_committing_pending_sha256="e" * 64)},
    }
    with pytest.raises((IntentRejected, ProofRejected, JournalRejected)):
        if change == "unknown_reason":
            journal.mark_hold(intent.deployment_attempt_id, reason="arbitrary secret", **binding(intent))
        else:
            accept(journal, intent, **params[change])
    assert observe(open_journal(root), intent) == claimed


@pytest.mark.parametrize("damage", ["empty", "duplicate", "noncanonical", "bad_phase", "bad_sequence", "wrong_intent_hash",
                                   "symlink", "hardlink", "fifo", "mode", "extra_temp"])
def test_damaged_journal_fences_new_claims(root, damage):
    intent = make_intent()
    journal = open_journal(root)
    claim(journal, intent)
    path = root / (intent.deployment_attempt_id + ".json")
    if damage == "empty":
        path.write_bytes(b"")
    elif damage == "duplicate":
        path.write_bytes(path.read_bytes()[:-1] + b', "version": 1}')
    elif damage == "noncanonical":
        path.write_bytes(path.read_bytes() + b"\n")
    elif damage in {"bad_phase", "bad_sequence", "wrong_intent_hash"}:
        data = json.loads(path.read_bytes())
        field, value = {"bad_phase": ("phase", "accepted"), "bad_sequence": ("sequence", 2),
                        "wrong_intent_hash": ("intent_sha256", "9" * 64)}[damage]
        data[field] = value
        path.write_text(json.dumps(data, sort_keys=True))
    elif damage in {"symlink", "hardlink", "fifo"}:
        target = root.parent / "other"
        target.write_bytes(path.read_bytes())
        target.chmod(0o600)
        path.unlink()
        if damage == "symlink":
            path.symlink_to(target)
        elif damage == "hardlink":
            os.link(target, path)
        else:
            os.mkfifo(path, 0o600)
    elif damage == "mode":
        path.chmod(0o644)
    else:
        (root / "abandoned.tmp").write_text("partial receipt")
    with pytest.raises(JournalRejected):
        observe(journal, intent)
    with pytest.raises(JournalRejected):
        claim(journal, next_intent())
    assert len(list(root.glob("*.json"))) == 1


def test_root_replacement_and_missing_root_are_not_bootstrapped(root):
    journal = open_journal(root)
    intent = make_intent()
    root.rename(root.with_name("old-root"))
    with pytest.raises(JournalRejected):
        claim(journal, intent)
    assert not root.exists()
    root.mkdir(mode=0o700)
    with pytest.raises(JournalRejected):
        claim(journal, intent)
    assert not list(root.iterdir())


def test_capacity_is_not_silently_evicted(root, monkeypatch):
    monkeypatch.setattr(journal_module, "_MAX_RECORDS", 1)
    journal = open_journal(root)
    intent = make_intent()
    claim(journal, intent)
    accepted = accept(journal, intent)
    with pytest.raises(JournalRejected, match="capacity"):
        claim(journal, next_intent())
    assert observe(journal, intent) == accepted


def test_persistence_failure_after_atomic_write_never_returns_claim(root, monkeypatch):
    journal = open_journal(root)
    intent = make_intent()
    real_save = journal_module.save_receipt

    def lost_ack(path, data):
        real_save(path, data)
        raise OSError("lost fsync acknowledgement")

    monkeypatch.setattr(journal_module, "save_receipt", lost_ack)
    with pytest.raises(JournalRejected):
        claim(journal, intent)
    assert observe(open_journal(root), intent).phase == "dispatching"
    with pytest.raises(JournalRejected):
        claim(journal, intent)


_CHILD = '''
import os, sys
from pathlib import Path
from examples.mcp_server.xloud_deploy_journal import LinkedDeployJournal, JournalRejected
root, dev, ino, source, digest, owner, mode = sys.argv[1:]
journal = LinkedDeployJournal(Path(root), expected_root_identity=(int(dev), int(ino)))
try:
    result = journal.claim_dispatch(Path(source).read_bytes(), expected_sha256=digest, expected_owner=owner)
except JournalRejected:
    sys.exit(23)
if result.phase != "dispatching":
    sys.exit(24)
if mode == "crash":
    os._exit(42)
sys.exit(0)
'''


def child_command(root, intent, source, mode):
    source.write_bytes(intent.canonical_bytes())
    dev, ino = lease(root)
    return [sys.executable, "-c", _CHILD, str(root), str(dev), str(ino), str(source), intent.intent_sha256,
            intent.owner_fingerprint, mode]


def test_two_independent_processes_cannot_claim_same_resource(root, tmp_path):
    first, second = make_intent(), next_intent()
    a = subprocess.Popen(child_command(root, first, tmp_path / "a", "normal"))
    b = subprocess.Popen(child_command(root, second, tmp_path / "b", "normal"))
    try:
        assert sorted([a.wait(timeout=10), b.wait(timeout=10)]) == [0, 23]
    finally:
        for child in (a, b):
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)
    assert len(list(root.glob("*.json"))) == 1
    views = [observe(open_journal(root), intent) for intent in (first, second)]
    assert sum(view is not None and view.phase == "dispatching" for view in views) == 1


def test_process_death_after_claim_leaves_persistent_hold(root, tmp_path):
    intent = make_intent()
    result = subprocess.run(child_command(root, intent, tmp_path / "source", "crash"), timeout=10, check=False)
    assert result.returncode == 42
    journal = open_journal(root)
    assert observe(journal, intent).phase == "dispatching"
    with pytest.raises(JournalRejected):
        claim(journal, next_intent())


def test_live_cross_process_lock_excludes_dispatch(root):
    child_script = '''
import sys
from pathlib import Path
from app.gitea_workflow_dispatch import operation_lock
with operation_lock(Path(sys.argv[1]), "xloud-linked-deploy-v1"):
    print("locked", flush=True)
    sys.stdin.readline()
'''
    child = subprocess.Popen([sys.executable, "-c", child_script, str(root)], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, text=True)
    try:
        assert select.select([child.stdout], [], [], 5)[0], "lock child did not start"
        assert child.stdout.readline().strip() == "locked"
        intent = make_intent()
        journal = open_journal(root)
        with pytest.raises(JournalRejected, match="busy"):
            claim(journal, intent)
        assert not list(root.glob("*.json"))
        child.stdin.write("release\n")
        child.stdin.flush()
        assert child.wait(timeout=5) == 0
        assert claim(journal, intent).phase == "dispatching"
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)
        child.stdin.close()
        child.stdout.close()


@pytest.mark.parametrize("damage", ["wrong_lkg", "pending_hash", "missing_proof", "false_elapsed", "bad_observation"])
def test_corrupt_accepted_record_cannot_release_resource(root, damage):
    intent = make_intent()
    journal = open_journal(root)
    claim(journal, intent)
    accept(journal, intent, observation=make_observation(intent, observed_committing_pending_sha256="d" * 64))
    path = root / (intent.deployment_attempt_id + ".json")
    data = json.loads(path.read_bytes())
    proof = data["acceptance"]
    if damage == "wrong_lkg":
        proof["observation"]["accepted_lkg_sha256"] = intent.prior_lkg_sha256
    elif damage == "pending_hash":
        proof["reported_committing_pending_sha256"] = "e" * 64
    elif damage == "missing_proof":
        del proof["stdout_sha256"]
    elif damage == "false_elapsed":
        proof["elapsed_seconds"] = True
    else:
        proof["observation"]["pending_absent"] = False
    path.write_text(json.dumps(data, sort_keys=True))
    with pytest.raises(JournalRejected):
        claim(journal, next_intent())


def test_acceptance_after_confirmed_transport_deadline_does_not_release(root):
    intent = make_intent()
    journal = open_journal(root)
    claimed = claim(journal, intent)
    path = root / (intent.deployment_attempt_id + ".json")
    before = path.read_bytes()
    with pytest.raises(JournalRejected, match="deadline"):
        accept(journal, intent, elapsed_seconds=intent.transport_wait_deadline_seconds + 0.01)
    assert path.read_bytes() == before
    assert observe(open_journal(root), intent) == claimed
    with pytest.raises(JournalRejected):
        claim(journal, next_intent())


def test_acceptance_at_exact_confirmed_transport_deadline(root):
    intent = make_intent()
    journal = open_journal(root)
    claim(journal, intent)
    accepted = accept(journal, intent, elapsed_seconds=intent.transport_wait_deadline_seconds)
    assert observe(open_journal(root), intent) == accepted
    assert claim(journal, next_intent()).sequence == 2


def test_persisted_acceptance_past_confirmed_deadline_fences_new_claim(root):
    intent = make_intent()
    journal = open_journal(root)
    claim(journal, intent)
    accept(journal, intent)
    path = root / (intent.deployment_attempt_id + ".json")
    data = json.loads(path.read_bytes())
    data["acceptance"]["elapsed_seconds"] = intent.transport_wait_deadline_seconds + 1
    path.write_text(json.dumps(data, sort_keys=True))
    before = path.read_bytes()
    with pytest.raises(JournalRejected):
        observe(open_journal(root), intent)
    with pytest.raises(JournalRejected):
        claim(open_journal(root), next_intent())
    assert path.read_bytes() == before
    assert len(list(root.glob("*.json"))) == 1
