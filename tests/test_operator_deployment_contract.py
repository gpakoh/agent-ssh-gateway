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


class ChainPhases:
    def __init__(self):
        self.calls = []
        self.fail_contracts = {"storage-v1"}

    def __call__(self, fd, phase, request, timeout):
        name = request["contract"]
        self.calls.append((name, phase))
        if name in self.fail_contracts and phase == "apply":
            raise ops.ContractError("phase_outcome_unknown")
        return {"version": 1, "status": ops.PHASE_STATUS[phase],
                "plan_sha256": request["plan_sha256"] or PLAN}


def predecessor(registration, name):
    path = registration[1] / (name + ".json")
    raw = path.read_bytes()
    record = json.loads(raw)
    return {
        "contract": name, "registration_sha256": record["registration_sha256"],
        "plan_token": record["plan_token"],
        "journal_sha256": hashlib.sha256(raw).hexdigest(),
    }


def successor(registration, name, link, *, version=2):
    directory = registration[0] / name
    shutil.copytree(registration[2], directory)
    spec = {**registration[3], "version": version, "predecessor": link}
    manifest = directory / "contract.json"
    manifest.chmod(0o600)
    manifest.write_text(json.dumps(spec))
    manifest.chmod(0o400)
    return manifest


@pytest.fixture
def uncertain(registration):
    fake = ChainPhases()
    api = runner(registration, fake)
    token = api.prepare("storage-v1")["plan_token"]
    with pytest.raises(ops.ContractError, match="phase_outcome_unknown"):
        api.apply("storage-v1", token)
    return api, fake, predecessor(registration, "storage-v1")


def test_exact_successor_preserves_old_journal_and_blocks_replay_and_forks(registration, uncertain):
    api, fake, link = uncertain
    old = registration[1] / "storage-v1.json"
    original = old.read_bytes()
    successor(registration, "storage-v2", link)
    successor(registration, "storage-sibling", link)
    token = api.prepare("storage-v2")["plan_token"]
    sibling_token = api.prepare("storage-sibling")["plan_token"]
    result = api.apply("storage-v2", token)
    assert result["status"] == "verified" and result["version"] == 1
    assert "predecessor" not in result
    assert old.read_bytes() == original
    record = json.loads((registration[1] / "storage-v2.json").read_bytes())
    assert record["version"] == 2 and record["predecessor"] == link
    assert api.status("storage-v2") == result
    assert api.status("storage-v1")["status"] == "uncertain"
    before = list(fake.calls)
    assert api.apply("storage-v2", token) == result
    for name, old_token in (("storage-v1", link["plan_token"]), ("storage-sibling", sibling_token)):
        with pytest.raises(ops.ContractError, match="project_operation_already_recorded"):
            api.apply(name, old_token)
    with pytest.raises(ops.ContractError, match="project_operation_already_recorded"):
        api.rollback("storage-v1", link["plan_token"])
    assert fake.calls == before
    assert api.rollback("storage-v2", token)["status"] == "rolled_back"
    assert old.read_bytes() == original


@pytest.mark.parametrize("fault", ["digest", "registration", "token", "missing", "state",
                                    "project", "self", "unknown_key"])
def test_successor_rejects_unqualified_predecessor_before_phase(registration, uncertain, fault):
    api, fake, link = uncertain
    link = dict(link)
    if fault == "digest":
        link["journal_sha256"] = "f" * 64
    elif fault == "registration":
        link["registration_sha256"] = "f" * 64
    elif fault == "token":
        link["plan_token"] = "f" * 64
    elif fault == "missing":
        link["contract"] = "missing"
    elif fault in ("state", "project"):
        path = registration[1] / "storage-v1.json"
        value = json.loads(path.read_bytes())
        if fault == "state":
            value["status"] = "verified"
        else:
            value["project"] = "other-project"
        path.write_text(json.dumps(value))
        link = predecessor(registration, "storage-v1")
    elif fault == "self":
        link["contract"] = "storage-v2"
    else:
        link["argv"] = ["anything"]
    successor(registration, "storage-v2", link)
    before = list(fake.calls)
    with pytest.raises(ops.ContractError):
        api.prepare("storage-v2")
    assert fake.calls == before
    assert not (registration[1] / "storage-v2.json").exists()


def test_successor_rechecks_predecessor_bytes_at_apply(registration, uncertain):
    api, fake, link = uncertain
    successor(registration, "storage-v2", link)
    token = api.prepare("storage-v2")["plan_token"]
    path = registration[1] / "storage-v1.json"
    path.write_bytes(path.read_bytes() + b"\n")
    before = list(fake.calls)
    with pytest.raises(ops.ContractError, match="predecessor_journal_mismatch"):
        api.apply("storage-v2", token)
    assert fake.calls == before
    assert not (registration[1] / "storage-v2.json").exists()


def test_successor_chain_requires_every_exact_ancestor(registration, uncertain):
    api, fake, first = uncertain
    successor(registration, "storage-v2", first)
    fake.fail_contracts.add("storage-v2")
    token = api.prepare("storage-v2")["plan_token"]
    with pytest.raises(ops.ContractError, match="phase_outcome_unknown"):
        api.apply("storage-v2", token)
    second = predecessor(registration, "storage-v2")
    successor(registration, "storage-v3", second)
    token = api.prepare("storage-v3")["plan_token"]
    before = list(fake.calls)
    original = (registration[1] / "storage-v1.json").read_bytes()
    (registration[1] / "storage-v1.json").write_bytes(original + b"\n")
    with pytest.raises(ops.ContractError, match="predecessor_journal_mismatch"):
        api.apply("storage-v3", token)
    assert fake.calls == before
    (registration[1] / "storage-v1.json").write_bytes(original)
    assert api.apply("storage-v3", token)["status"] == "verified"
    assert api.status("storage-v2")["status"] == "uncertain"


def test_verified_successor_continues_mixed_chain_and_blocks_prior_rollback(
    registration, uncertain,
):
    api, fake, first = uncertain
    old = registration[1] / "storage-v1.json"
    original = old.read_bytes()
    successor(registration, "storage-v2", first)
    token = api.prepare("storage-v2")["plan_token"]
    assert api.apply("storage-v2", token)["status"] == "verified"
    previous = registration[1] / "storage-v2.json"
    previous_bytes = previous.read_bytes()
    link = {**predecessor(registration, "storage-v2"), "status": "verified"}
    successor(registration, "dependency-v1", link, version=3)
    successor(registration, "dependency-sibling", link, version=3)
    next_token = api.prepare("dependency-v1")["plan_token"]
    sibling_token = api.prepare("dependency-sibling")["plan_token"]
    assert api.apply("dependency-v1", next_token)["status"] == "verified"
    record = json.loads((registration[1] / "dependency-v1.json").read_bytes())
    assert record["version"] == 3 and record["predecessor"] == link
    assert api.status("dependency-v1")["version"] == 1
    assert api.status("storage-v2")["status"] == "verified"
    before = list(fake.calls)
    with pytest.raises(ops.ContractError, match="project_operation_already_recorded"):
        api.rollback("storage-v2", token)
    with pytest.raises(ops.ContractError, match="project_operation_already_recorded"):
        api.apply("dependency-sibling", sibling_token)
    assert fake.calls == before
    assert old.read_bytes() == original
    assert previous.read_bytes() == previous_bytes


@pytest.mark.parametrize("status", ["uncertain", "started", "rolled_back", "rollback_uncertain"])
def test_verified_successor_requires_actual_verified_predecessor(
    registration, uncertain, status,
):
    api, fake, _ = uncertain
    old = registration[1] / "storage-v1.json"
    record = json.loads(old.read_bytes())
    record["status"] = status
    old.write_text(json.dumps(record))
    link = {**predecessor(registration, "storage-v1"), "status": "verified"}
    successor(registration, "dependency-v1", link, version=3)
    before = list(fake.calls)
    with pytest.raises(ops.ContractError, match="predecessor_journal_mismatch"):
        api.prepare("dependency-v1")
    assert fake.calls == before


@pytest.mark.parametrize("version,status", [(2, "verified"), (3, None), (3, "uncertain")])
def test_successor_version_requires_explicit_compatible_state(
    registration, uncertain, version, status,
):
    api, fake, link = uncertain
    if status is not None:
        link = {**link, "status": status}
    successor(registration, "dependency-v1", link, version=version)
    before = list(fake.calls)
    with pytest.raises(ops.ContractError, match="invalid_registration"):
        api.prepare("dependency-v1")
    assert fake.calls == before


def test_verified_successor_rechecks_exact_predecessor_at_apply(registration):
    fake = Phases()
    api = runner(registration, fake)
    token = api.prepare("storage-v1")["plan_token"]
    api.apply("storage-v1", token)
    api.run_phase = ChainPhases()
    link = {**predecessor(registration, "storage-v1"), "status": "verified"}
    successor(registration, "dependency-v1", link, version=3)
    next_token = api.prepare("dependency-v1")["plan_token"]
    old = registration[1] / "storage-v1.json"
    old.write_bytes(old.read_bytes() + b"\n")
    with pytest.raises(ops.ContractError, match="predecessor_journal_mismatch"):
        api.apply("dependency-v1", next_token)
    assert not (registration[1] / "dependency-v1.json").exists()


def test_v2_journal_descriptor_must_match_registration(registration, uncertain):
    api, _, link = uncertain
    successor(registration, "storage-v2", link)
    token = api.prepare("storage-v2")["plan_token"]
    api.apply("storage-v2", token)
    path = registration[1] / "storage-v2.json"
    record = json.loads(path.read_bytes())
    record["predecessor"]["journal_sha256"] = "f" * 64
    path.write_text(json.dumps(record))
    with pytest.raises(ops.ContractError, match="registration_changed"):
        api.status("storage-v2")
    with pytest.raises(ops.ContractError, match="rollback_identity_mismatch"):
        api.rollback("storage-v2", token)


def test_real_successor_executes_pinned_programs_and_preserves_failed_receipt(registration):
    registry, state, first_dir, spec = registration

    def install_programs(directory, name, fail_apply):
        manifest = directory / "contract.json"
        value = json.loads(manifest.read_bytes())
        for phase in ops.PHASES:
            path = directory / phase
            source = (
                "#!/usr/bin/python3\nimport json, sys\n"
                "r = json.load(sys.stdin)\n"
                f"assert r['contract'] == {name!r} and r['phase'] == {phase!r}\n"
            )
            if fail_apply and phase == "apply":
                source += "sys.exit(2)\n"
            else:
                source += (
                    f"print(json.dumps(dict(version=1, status={ops.PHASE_STATUS[phase]!r}, "
                    f"plan_sha256=r['plan_sha256'] or {PLAN!r})))\n"
                )
            path.chmod(0o700)
            path.write_text(source)
            path.chmod(0o500)
            value["phases"][phase] = hashlib.sha256(path.read_bytes()).hexdigest()
        manifest.chmod(0o600)
        manifest.write_text(json.dumps(value))
        manifest.chmod(0o400)

    install_programs(first_dir, "storage-v1", True)
    api = ops.OperatorContracts(registry, state, owner_uid=os.getuid())
    token = api.prepare("storage-v1")["plan_token"]
    with pytest.raises(ops.ContractError, match="phase_outcome_unknown"):
        api.apply("storage-v1", token)
    first_journal = state / "storage-v1.json"
    original = first_journal.read_bytes()
    manifest = successor(registration, "storage-v2", predecessor(registration, "storage-v1"))
    install_programs(manifest.parent, "storage-v2", False)
    token = api.prepare("storage-v2")["plan_token"]
    assert api.apply("storage-v2", token)["status"] == "verified"
    assert first_journal.read_bytes() == original
    assert api.rollback("storage-v2", token)["status"] == "rolled_back"
