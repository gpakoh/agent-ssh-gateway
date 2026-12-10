"""Bridge registered host operator contracts into existing recovery confirmation.

Operator-owned process configuration selects exact SSH target, project and
manifest digest. The remote root-owned runner is a fixed executable, never
a caller-selected script, path, shell command or argument list.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from typing import Any

from examples.mcp_server.ssh_targets import Target, execute_target, load_targets

CONTRACT = "operator-deployment-v1"
_CONFIG_ENV = "MCP_OPERATOR_DEPLOYMENT_CONTRACTS"
_RUNNER = "/usr/local/sbin/gateway-operator-deployment-contract"
_NAME = re.compile(r"[a-z][a-z0-9_-]{0,63}\Z")
_SHA = re.compile(r"[0-9a-f]{64}\Z")
_STATES = {"absent", "started", "uncertain", "verified", "rollback_started",
           "rollback_uncertain", "rolled_back"}


def _match(pattern: re.Pattern[str], value: Any) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, entry in pairs:
        if key in value:
            raise ValueError("duplicate key")
        value[key] = entry
    return value


def _json(raw: str) -> dict[str, Any]:
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > 16384:
        raise ValueError("invalid bounded operator JSON")
    result = json.loads(raw, object_pairs_hook=_unique_pairs)
    if not isinstance(result, dict):
        raise ValueError("invalid operator JSON object")
    return result


def _catalog() -> dict[str, dict[str, str]]:
    raw = os.environ.get(_CONFIG_ENV, "")
    if not raw:
        return {}
    try:
        value = _json(raw)
        if set(value) != {"version", "contracts"} or type(value["version"]) is not int or value["version"] != 1:
            raise ValueError
        contracts = value["contracts"]
        if not isinstance(contracts, dict) or len(contracts) > 16:
            raise ValueError
        for name, spec in contracts.items():
            if (
                not _match(_NAME, name) or not isinstance(spec, dict)
                or set(spec) != {"target", "project", "registration_sha256"}
                or not _match(_NAME, spec["target"]) or not _match(_NAME, spec["project"])
                or not _match(_SHA, spec["registration_sha256"])
            ):
                raise ValueError
        return contracts
    except (ValueError, UnicodeError, RecursionError):
        raise ValueError("Invalid operator deployment allowlist") from None


def registered_ids() -> list[str]:
    return sorted(_catalog())


def _binding(contract_id: str) -> tuple[dict[str, str], Target, str]:
    if not _match(_NAME, contract_id):
        raise ValueError("Invalid operator contract ID")
    spec = _catalog().get(contract_id)
    if spec is None:
        raise ValueError("Unknown or unconfigured operator contract")
    try:
        profile = load_targets().get(spec["target"])
    except (ValueError, OSError):
        raise ValueError("Operator SSH target unavailable") from None
    if profile is None:
        raise ValueError("Operator SSH target unavailable")
    # Include the target profile in the confirmation lease; no key bytes or
    # environment values are returned. The SSH executor also compares the
    # exact profile at connection time against this admitted profile.
    encoded = json.dumps(
        {"contract": contract_id, "spec": spec, "host": profile.host,
         "port": profile.port, "user": profile.username, "key": str(profile.key_file)},
        sort_keys=True, separators=(",", ":"),
    ).encode()
    return spec, profile, hashlib.sha256(encoded).hexdigest()


def _validate_receipt(raw: Any, contract_id: str, spec: dict[str, str],
                      phase: str, expected_token: str | None) -> dict[str, Any]:
    if not isinstance(raw, dict) or type(raw.get("exit_code")) is not int or raw["exit_code"] != 0:
        raise RuntimeError("Registered operator action did not return a successful receipt")
    try:
        result = _json(raw.get("stdout", ""))
        status = result.get("status")
        expected = {"prepare": {"ready"}, "status": _STATES,
                    "apply": {"verified"}, "rollback": {"rolled_back"}}[phase]
        if (
            not isinstance(status, str) or status not in expected
            or type(result.get("version")) is not int or result["version"] != 1
            or result.get("contract") != contract_id or result.get("project") != spec["project"]
            or result.get("registration_sha256") != spec["registration_sha256"]
            or result.get("accepted_lkg") is not False or result.get("authorizes_mutation") is not False
        ):
            raise ValueError
        keys = {"version", "contract", "project", "status", "registration_sha256",
                "accepted_lkg", "authorizes_mutation"}
        if status != "absent":
            keys |= {"plan_sha256", "plan_token"}
            if not all(_match(_SHA, result.get(k)) for k in ("plan_sha256", "plan_token")):
                raise ValueError
            # Recompute the same canonical host plan lease, rather than
            # accepting an arbitrary opaque token from untrusted stdout.
            token = hashlib.sha256(json.dumps(
                {"version": 1, "contract": contract_id,
                 "registration_sha256": spec["registration_sha256"],
                 "plan_sha256": result["plan_sha256"]},
                sort_keys=True, separators=(",", ":"), ensure_ascii=True,
            ).encode()).hexdigest()
            if token != result["plan_token"] or (expected_token is not None and token != expected_token):
                raise ValueError
        if set(result) != keys:
            raise ValueError
        return result
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise RuntimeError("Registered operator receipt failed verification") from None


async def _call(contract_id: str, phase: str, *, token: str | None = None,
                expected_binding: str | None = None, timeout: int = 120) -> tuple[dict[str, Any], str]:
    if phase not in {"prepare", "status", "apply", "rollback"}:
        raise ValueError("Unsupported operator phase")
    spec, profile, binding = _binding(contract_id)
    if expected_binding is not None and expected_binding != binding:
        raise ValueError("Operator registration or target changed")
    if phase in {"apply", "rollback"}:
        if not _match(_SHA, token):
            raise ValueError("Invalid operator plan token")
    elif token is not None:
        raise ValueError("Unexpected operator plan token")
    argv = ["sudo", "-n", _RUNNER, phase, contract_id,
            "--registration-sha256", spec["registration_sha256"]]
    if token is not None:
        argv += ["--plan-token", token]
    try:
        raw = await asyncio.to_thread(
            execute_target, target=profile.name, argv=argv,
            expected_target=profile, timeout_s=max(1, min(timeout, 120)),
        )
    except Exception:
        # Disconnect, timeout and policy rejection must never be treated as
        # evidence that a remote mutation did not run. Do not retry.
        raise RuntimeError("Registered operator outcome unknown; inspect durable status") from None
    return _validate_receipt(raw, contract_id, spec, phase, token), binding


async def status(contract_id: str) -> dict[str, Any]:
    receipt, _ = await _call(contract_id, "status")
    return receipt


async def prepare(contract_id: str, operation: str) -> dict[str, str]:
    if operation not in {"apply", "rollback"}:
        raise ValueError("Operator operation must be apply or rollback")
    receipt, binding = await _call(contract_id, "prepare" if operation == "apply" else "status")
    if operation == "rollback" and receipt["status"] not in {"started", "uncertain", "verified"}:
        raise RuntimeError("No eligible recorded operator operation for rollback")
    return {"binding": binding, "plan_token": receipt["plan_token"]}


async def execute(contract_id: str, operation: str, binding: str,
                  plan_token: str, timeout: int = 120) -> dict[str, Any]:
    if operation not in {"apply", "rollback"}:
        raise ValueError("Operator operation must be apply or rollback")
    if not _match(_SHA, binding) or not _match(_SHA, plan_token):
        raise ValueError("Invalid operator confirmation pins")
    receipt, _ = await _call(contract_id, operation, token=plan_token,
                             expected_binding=binding, timeout=timeout)
    return receipt
