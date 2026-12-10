"""Regression tests for the root-owned, phase-separated operator contract."""
from __future__ import annotations

import hashlib
import json
import os
import shutil

import pytest

from scripts import operator_deployment_contract as ops

PLAN = "a" * 64
REVISION = "b" * 40


@pytest.fixture
def registration(tmp_path):
    registry = tmp_path / "registry"
    state = tmp_path / "state"
    registry.mkdir(mode=0o700)
    state.mkdir(mode=0o700)
    directory = registry / "storage-v1"
    directory.mkdir(mode=0o700)
    phases = {}
    for phase in ops.PHASES:
        path = directory / phase
        path.write_text("#!/bin/sh\nexit 0\n")
        path.chmod(0o500)
        phases[phase] = hashlib.sha256(path.read_bytes()).hexdigest()
    spec = {
        "version": 1,
        "project": "fixture",
        "revision": REVISION,
        "phases": phases,
        "timeout_seconds": 30,
    }
    manifest = directory / "contract.json"
    manifest.write_text(json.dumps(spec))
    manifest.chmod(0o400)
    return registry, state, directory, spec


def runner(registration, fake):
    registry, state, _, _ = registration
    return ops.OperatorContracts(registry, state, owner_uid=os.getuid(), run_phase=fake)


class Phases:
    def __init__(self):
        self.calls = []
        self.plan = PLAN
        self.fail = None
        self.bad_receipt = False

    def __call__(self, fd, phase, request, timeout):
        self.calls.append(phase)
        assert timeout == 30
        assert request["contract"] == "storage-v1"
        assert request["project"] == "fixture"
        assert request["revision"] == REVISION
        if phase == self.fail:
            raise ops.ContractError("phase_outcome_unknown")
        if self.bad_receipt:
            return {"version": 1, "status": "ready", "plan_sha256": self.plan, "secret": "never return"}
        return {
            "version": 1,
            "status": ops.PHASE_STATUS[phase],
            "plan_sha256": self.plan,
        }


def test_prepare_is_read_only_and_apply_is_revalidated_and_verified(registration):
    fake = Phases()
    api = runner(registration, fake)
    prepared = api.prepare("storage-v1")
    assert prepared["status"] == "ready"
    assert prepared["authorizes_mutation"] is False
    assert fake.calls == ["prepare"]
    assert not list(registration[1].glob("*.json"))
    result = api.apply("storage-v1", prepared["plan_token"])
    assert result["status"] == "verified"
    assert fake.calls == ["prepare", "prepare", "apply", "verify"]
    assert api.status("storage-v1")["status"] == "verified"
    assert api.apply("storage-v1", prepared["plan_token"])["status"] == "verified"
    assert fake.calls == ["prepare", "prepare", "apply", "verify"]


def test_plan_drift_refuses_before_mutation(registration):
    fake = Phases()
    api = runner(registration, fake)
    token = api.prepare("storage-v1")["plan_token"]
    fake.plan = "c" * 64
    with pytest.raises(ops.ContractError, match="plan_changed"):
        api.apply("storage-v1", token)
    assert fake.calls == ["prepare", "prepare"]
    assert not list(registration[1].glob("*.json"))


@pytest.mark.parametrize("phase", ["apply", "verify"])
def test_unknown_outcome_is_not_replayed(registration, phase):
    fake = Phases()
    api = runner(registration, fake)
    token = api.prepare("storage-v1")["plan_token"]
    fake.fail = phase
    with pytest.raises(ops.ContractError, match="outcome_unknown"):
        api.apply("storage-v1", token)
    assert api.status("storage-v1")["status"] == "uncertain"
    before = list(fake.calls)
    with pytest.raises(ops.ContractError, match="unresolved_operation"):
        api.apply("storage-v1", token)
    assert fake.calls == before


def test_explicit_rollback_has_separate_verification_and_no_replay(registration):
    fake = Phases()
    api = runner(registration, fake)
    token = api.prepare("storage-v1")["plan_token"]
    api.apply("storage-v1", token)
    assert api.rollback("storage-v1", token)["status"] == "rolled_back"
    assert fake.calls[-2:] == ["rollback", "verify_rollback"]
    before = list(fake.calls)
    assert api.rollback("storage-v1", token)["status"] == "rolled_back"
    assert fake.calls == before


def test_invalid_receipt_never_exposes_untrusted_output(registration):
    fake = Phases()
    fake.bad_receipt = True
    with pytest.raises(ops.ContractError, match="invalid_phase_receipt") as exc:
        runner(registration, fake).prepare("storage-v1")
    assert "secret" not in str(exc.value)


@pytest.mark.parametrize("change", ["symlink", "writeable", "digest", "unknown_key", "duplicate_key"])
def test_registry_fails_closed_before_execution(registration, change):
    _, _, directory, spec = registration
    path = directory / "prepare"
    manifest = directory / "contract.json"
    if change == "symlink":
        path.unlink()
        path.symlink_to(directory / "apply")
    elif change == "writeable":
        path.chmod(0o522)
    elif change == "digest":
        path.chmod(0o700)
        path.write_text("changed")
        path.chmod(0o500)
    else:
        manifest.chmod(0o600)
        if change == "unknown_key":
            spec["argv"] = ["sh", "-c", "anything"]
            manifest.write_text(json.dumps(spec))
        else:
            manifest.write_text(json.dumps(spec).replace('"version": 1', '"version": 1, "version": 1'))
        manifest.chmod(0o400)
    fake = Phases()
    with pytest.raises(ops.ContractError):
        runner(registration, fake).prepare("storage-v1")
    assert fake.calls == []


@pytest.mark.parametrize("name", ["../storage-v1", "/tmp/storage-v1", "unknown", "a" * 100])
def test_caller_cannot_choose_paths_or_unregistered_contracts(registration, name):
    fake = Phases()
    with pytest.raises(ops.ContractError):
        runner(registration, fake).prepare(name)
    assert fake.calls == []


def test_other_registered_version_cannot_bypass_project_journal(registration):
    fake = Phases()
    api = runner(registration, fake)
    token = api.prepare("storage-v1")["plan_token"]
    api.apply("storage-v1", token)
    shutil.copytree(registration[2], registration[0] / "storage-v2")
    before = list(fake.calls)
    with pytest.raises(ops.ContractError, match="project_operation_already_recorded"):
        api.prepare("storage-v2")
    assert fake.calls == before


def test_real_pinned_programs_execute_with_fixed_request_and_verified_receipt(registration):
    registry, state, directory, spec = registration
    for phase in ops.PHASES:
        path = directory / phase
        source = (
            "#!/usr/bin/python3\nimport json, sys\n"
            "r = json.load(sys.stdin)\n"
            "assert len(sys.argv) == 1 and r['project'] == 'fixture'\n"
            f"assert r['phase'] == {phase!r}\n"
            f"print(json.dumps(dict(version=1, status={ops.PHASE_STATUS[phase]!r}, "
            f"plan_sha256=r['plan_sha256'] or {PLAN!r})))\n"
        )
        path.chmod(0o700)
        path.write_text(source)
        path.chmod(0o500)
        spec["phases"][phase] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest = directory / "contract.json"
    manifest.chmod(0o600)
    manifest.write_text(json.dumps(spec))
    manifest.chmod(0o400)
    api = ops.OperatorContracts(registry, state, owner_uid=os.getuid())
    token = api.prepare("storage-v1")["plan_token"]
    assert api.apply("storage-v1", token)["status"] == "verified"
    assert api.rollback("storage-v1", token)["status"] == "rolled_back"
