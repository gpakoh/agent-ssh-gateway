"""Use existing high-risk confirmation dispatch with operator-owned registration."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from examples.mcp_server.mcp_infra import operator_deployment as ops
from examples.mcp_server.mcp_infra.adapters import docker
from examples.mcp_server.ssh_targets import Target

REG = "a" * 64
PLAN = "b" * 64
CID = "storage-v1"
PROJECT = "fixture"
TOKEN = hashlib.sha256(json.dumps(
    {"version": 1, "contract": CID, "registration_sha256": REG, "plan_sha256": PLAN},
    sort_keys=True, separators=(",", ":"), ensure_ascii=True,
).encode()).hexdigest()


def receipt(phase_status, **extra):
    result = {"version": 1, "contract": CID, "project": PROJECT, "status": phase_status,
              "registration_sha256": REG, "accepted_lkg": False, "authorizes_mutation": False}
    if phase_status != "absent":
        result.update(plan_sha256=PLAN, plan_token=TOKEN)
    result.update(extra)
    return {"exit_code": 0, "stdout": json.dumps(result)}


@pytest.fixture
def registered(monkeypatch):
    config = {"version": 1, "contracts": {CID: {
        "target": "host-a", "project": PROJECT, "registration_sha256": REG}}}
    monkeypatch.setenv("MCP_OPERATOR_DEPLOYMENT_CONTRACTS", json.dumps(config))
    target = Target("host-a", "192.0.2.1", 22, "operator", Path("/keys/a"))
    monkeypatch.setattr(ops, "load_targets", lambda: {"host-a": target})
    run = Mock(side_effect=lambda **kw: receipt({
        "prepare": "ready", "status": "verified",
        "apply": "verified", "rollback": "rolled_back",
    }[kw["argv"][3]]))
    monkeypatch.setattr(ops, "execute_target", run)
    return config, target, run


@pytest.mark.asyncio
async def test_existing_confirm_dispatch_and_status(registered):
    import examples.mcp_server.server as srv
    _, profile, run = registered
    result = await docker.docker_recover_deployment(
        ops.CONTRACT, {"contract_id": CID, "operation": "apply"})
    assert result["ok"]
    assert run.call_count == 1
    assert run.call_args.kwargs["argv"] == [
        "sudo", "-n", ops._RUNNER, "prepare", CID, "--registration-sha256", REG]
    assert run.call_args.kwargs["expected_target"] == profile
    action, _ = srv._confirm_store.peek_action_id(result["result"]["action_id"])
    assert action is not None and action.risk == "high"
    assert action.required_scope == "mcp:docker:admin"
    assert action.kwargs["pins"]["plan_token"] == TOKEN
    accepted = await docker._docker_recover_deployment_impl(**action.kwargs)
    assert accepted["ok"] and accepted["result"]["status"] == "verified"
    assert accepted["result"]["accepted_lkg"] is False
    assert run.call_args.kwargs["argv"][-2:] == ["--plan-token", TOKEN]
    observed = await docker.docker_recover_deployment(
        ops.CONTRACT, {"contract_id": CID, "operation": "status"})
    assert observed["ok"] and observed["result"]["status"] == "verified"
    assert "action_id" not in observed["result"]


@pytest.mark.asyncio
async def test_unregistered_or_extra_arguments_never_execute(registered):
    _, _, run = registered
    for params in (
        {"contract_id": "../storage-v1", "operation": "apply"},
        {"contract_id": "unknown", "operation": "apply"},
        {"contract_id": CID, "operation": "shell"},
        {"contract_id": CID, "operation": "apply", "command": "anything"},
    ):
        result = await docker.docker_recover_deployment(ops.CONTRACT, params)
        assert not result["ok"]
    run.assert_not_called()


@pytest.mark.asyncio
async def test_target_or_registration_drift_refuses_confirmation(registered, monkeypatch):
    config, target, run = registered
    pins = await ops.prepare(CID, "apply")
    monkeypatch.setattr(ops, "load_targets", lambda: {
        "host-a": Target("host-a", "192.0.2.2", 22, target.username, target.key_file)})
    with pytest.raises(ValueError, match="changed"):
        await ops.execute(CID, "apply", **pins)
    monkeypatch.setattr(ops, "load_targets", lambda: {"host-a": target})
    config["contracts"][CID]["registration_sha256"] = "c" * 64
    monkeypatch.setenv("MCP_OPERATOR_DEPLOYMENT_CONTRACTS", json.dumps(config))
    with pytest.raises(ValueError, match="changed"):
        await ops.execute(CID, "apply", **pins)
    assert run.call_count == 1


@pytest.mark.asyncio
async def test_transport_timeout_is_ambiguous_without_replay(registered):
    _, _, run = registered
    pins = await ops.prepare(CID, "apply")
    run.side_effect = TimeoutError("private diagnostic")
    result = await docker._execute_operator_deployment(contract_id=CID, operation="apply", **pins)
    assert not result["ok"]
    assert result["error"]["code"] == "DEPLOY_CONTRACT_OUTCOME_AMBIGUOUS"
    assert "private diagnostic" not in repr(result)
    assert run.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [
    {"accepted_lkg": True}, {"plan_token": "c" * 64}, {"secret": "private"},
    {"project": "other"}, {"status": "applied"},
])
async def test_bad_receipt_is_not_acceptance(registered, extra):
    _, _, run = registered
    run.side_effect = None
    run.return_value = receipt("ready", **extra)
    with pytest.raises(RuntimeError, match="verification"):
        await ops.prepare(CID, "apply")


@pytest.mark.asyncio
async def test_catalog_absent_configuration_and_separate_rollback(registered, monkeypatch):
    _, _, run = registered
    result = await docker.docker_recovery_catalog()
    entry = next(x for x in result["result"]["contracts"] if x["id"] == ops.CONTRACT)
    assert entry["configured_contracts"] == [CID]
    pins = await ops.prepare(CID, "rollback")
    assert run.call_args.kwargs["argv"][3] == "status"
    rolled = await ops.execute(CID, "rollback", **pins)
    assert rolled["status"] == "rolled_back"
    assert run.call_args.kwargs["argv"][3] == "rollback"
    monkeypatch.delenv("MCP_OPERATOR_DEPLOYMENT_CONTRACTS")
    assert ops.registered_ids() == []
    with pytest.raises(ValueError, match="unconfigured"):
        await ops.prepare(CID, "apply")
