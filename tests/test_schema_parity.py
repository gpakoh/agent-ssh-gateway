"""Parameter-level schema parity between the live FastMCP registry and a
client-reported callable surface (issue #876, P1-02).

Name-only parity cannot catch the drift class that blocked real callers:
``reconcile_only`` missing from a callable signature, ``source_mode`` enum
values dropped, a required flag flipped.  These tests pin the diff that
``tools_manifest`` now reports for client-supplied schemas.
"""

from __future__ import annotations

import importlib
import os
from typing import Any
from unittest.mock import patch

import pytest

from examples.mcp_server.mcp_infra.tool_registry import compute_toolset_hash
from examples.mcp_server.surface_parity import (
    MAX_CLIENT_VISIBLE_SCHEMA_BYTES,
    MAX_CLIENT_VISIBLE_SCHEMAS,
    canonical_schema,
    clear_all_attestations_for_tests,
    clear_session_attestation,
    diff_client_schemas,
    load_accumulated_client_visible_schemas,
    normalize_client_visible_schemas,
    record_client_visible_schemas,
    schema_parity_report,
)
from examples.mcp_server.tools_manifest import build_manifest


@pytest.fixture(autouse=True)
def _clear_schema_attestations() -> None:
    clear_all_attestations_for_tests()
    yield
    clear_all_attestations_for_tests()


class SchemaTool:
    """Registered-tool stand-in carrying a JSON Schema ``parameters`` dict."""

    def __init__(self, name: str, parameters: dict[str, Any]) -> None:
        self.name = name
        self.description = f"{name} description"
        self.parameters = parameters


def _push_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "project": {"type": "string"},
            "reconcile_only": {"type": "boolean", "default": False},
            "source_mode": {"enum": ["committed_head", "dirty_worktree_snapshot"]},
            "mode": {"type": "string", "default": "merge"},
        },
        "required": ["project"],
    }


def _tools() -> list[SchemaTool]:
    return [
        SchemaTool("gitea_push_verified_commit", _push_schema()),
        SchemaTool("health", {"type": "object", "properties": {}}),
    ]


def test_canonical_schema_normalizes_nullable_anyof_and_ordering() -> None:
    a = {
        "type": "object",
        "properties": {
            "history_cursor": {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None},
            "mode": {"type": "string", "enum": ["merge", "squash"]},
        },
        "required": ["mode", "history_cursor"],
    }
    b = {
        "type": "object",
        "properties": {
            "mode": {"type": "string", "enum": ["squash", "merge"]},
            "history_cursor": {"type": ["string", "null"], "default": None},
        },
        "required": ["history_cursor", "mode"],
    }
    assert canonical_schema(a) == canonical_schema(b)


def test_canonical_schema_ignores_descriptions_and_titles() -> None:
    a = {
        "type": "object",
        "properties": {"x": {"type": "string", "description": "one", "title": "X"}},
    }
    b = {"type": "object", "properties": {"x": {"type": "string", "description": "two"}}}
    assert canonical_schema(a) == canonical_schema(b)


def test_canonical_schema_preserves_enum_and_default() -> None:
    a = {"type": "object", "properties": {"x": {"enum": ["a", "b"], "default": "a"}}}
    b = {"type": "object", "properties": {"x": {"enum": ["a", "c"], "default": "a"}}}
    c = {"type": "object", "properties": {"x": {"enum": ["a", "b"], "default": "b"}}}
    assert canonical_schema(a) != canonical_schema(b)
    assert canonical_schema(a) != canonical_schema(c)


def test_diff_detects_missing_parameter_with_tool_and_field() -> None:
    client = _push_schema()
    del client["properties"]["reconcile_only"]
    drift = diff_client_schemas(
        {"gitea_push_verified_commit": _push_schema()},
        {"gitea_push_verified_commit": client},
    )
    assert drift == [
        {
            "tool": "gitea_push_verified_commit",
            "parameter": "reconcile_only",
            "field": "missing_in_client",
            "server": {"type": "boolean", "default": False},
            "client": None,
        }
    ]


def test_diff_detects_type_required_enum_and_default_drift() -> None:
    client = _push_schema()
    client["properties"]["reconcile_only"] = {"type": "string", "default": False}
    client["properties"]["source_mode"] = {"enum": ["committed_head"]}
    client["properties"]["mode"] = {"type": "string", "default": "squash"}
    client["required"] = ["project", "reconcile_only"]
    drift = diff_client_schemas(
        {"gitea_push_verified_commit": _push_schema()},
        {"gitea_push_verified_commit": client},
    )
    by_field = {(d["parameter"], d["field"]) for d in drift}
    assert by_field == {
        ("reconcile_only", "type"),
        ("reconcile_only", "required"),
        ("source_mode", "enum"),
        ("mode", "default"),
    }
    entry = next(d for d in drift if d["parameter"] == "source_mode")
    assert entry["server"] == ["committed_head", "dirty_worktree_snapshot"]
    assert entry["client"] == ["committed_head"]


def test_diff_detects_extra_client_parameter_and_missing_tool() -> None:
    client = _push_schema()
    client["properties"]["surprise"] = {"type": "integer"}
    drift = diff_client_schemas(
        {"gitea_push_verified_commit": _push_schema()},
        {"gitea_push_verified_commit": client},
    )
    assert drift == [
        {
            "tool": "gitea_push_verified_commit",
            "parameter": "surprise",
            "field": "extra_in_client",
            "server": None,
            "client": {"type": "integer"},
        }
    ]

    missing_tool = diff_client_schemas(
        {"gitea_push_verified_commit": _push_schema()},
        {"other_tool": {"type": "object", "properties": {}}},
    )
    assert missing_tool == [
        {
            "tool": "gitea_push_verified_commit",
            "parameter": None,
            "field": "missing_in_client",
            "server": _push_schema(),
            "client": None,
        }
    ]


def test_diff_ignores_description_only_differences() -> None:
    client = _push_schema()
    client["properties"]["project"] = {"type": "string", "description": "rewritten"}
    assert (
        diff_client_schemas(
            {"gitea_push_verified_commit": _push_schema()},
            {"gitea_push_verified_commit": client},
        )
        == []
    )


def test_schema_parity_report_ok_and_drift() -> None:
    ok = schema_parity_report(
        {"gitea_push_verified_commit": _push_schema()},
        {"gitea_push_verified_commit": _push_schema()},
    )
    assert ok == {
        "status": "ok",
        "checked_tools": ["gitea_push_verified_commit"],
        "drift": [],
    }

    drifted = schema_parity_report(
        {"gitea_push_verified_commit": _push_schema()},
        {"gitea_push_verified_commit": {"type": "object", "properties": {}}},
    )
    assert drifted["status"] == "drift"
    assert drifted["checked_tools"] == ["gitea_push_verified_commit"]
    assert {d["parameter"] for d in drifted["drift"]} == {
        "project",
        "reconcile_only",
        "source_mode",
        "mode",
    }


def test_schema_parity_report_not_supplied_and_unknown_for_missing_client_schema() -> None:
    assert schema_parity_report({"a": {}}, None) == {
        "status": "not_supplied",
        "checked_tools": [],
        "drift": [],
    }
    report = schema_parity_report(
        {"a": {"type": "object", "properties": {}}, "b": {"type": "object", "properties": {}}},
        {"a": {"type": "object", "properties": {}}},
    )
    assert report["status"] == "unknown"
    assert report["checked_tools"] == ["a"]
    assert report["unknown_tools"] == ["b"]


def test_manifest_include_schemas_exposes_live_parameters() -> None:
    result = build_manifest(_tools(), mode_override="mcp_client", include_schemas=True)
    entry = next(t for t in result["tools"] if t["name"] == "gitea_push_verified_commit")
    assert entry["input_schema"] == _push_schema()

    default = build_manifest(_tools(), mode_override="mcp_client")
    assert all("input_schema" not in t for t in default["tools"])


def test_manifest_reports_schema_drift_and_requests_refresh_when_bound() -> None:
    client_schema = _push_schema()
    del client_schema["properties"]["reconcile_only"]
    result = build_manifest(
        _tools(),
        mode_override="mcp_client_write",
        client_visible_schemas={"gitea_push_verified_commit": client_schema},
        client_observation_status="supplied_bound",
    )
    contract = result["operator_surface_contract"]
    parity = contract["schema_parity"]
    assert parity["status"] == "drift"
    assert parity["drift"] == [
        {
            "tool": "gitea_push_verified_commit",
            "parameter": "reconcile_only",
            "field": "missing_in_client",
            "server": {"type": "boolean", "default": False},
            "client": None,
        }
    ]
    assert contract["catalog_refresh"]["refresh_required"] is True
    assert contract["catalog_refresh"]["refresh_reason"] == "session_bound_reported_schema_mismatch"


def test_manifest_schema_drift_unbound_reports_without_mandating_refresh() -> None:
    result = build_manifest(
        _tools(),
        mode_override="mcp_client_write",
        client_visible_schemas={"gitea_push_verified_commit": {"type": "object", "properties": {}}},
        client_observation_status="supplied_unbound",
    )
    contract = result["operator_surface_contract"]
    assert contract["schema_parity"]["status"] == "drift"
    assert contract["catalog_refresh"]["refresh_required"] is False


def test_manifest_no_client_schemas_keeps_parity_not_supplied() -> None:
    result = build_manifest(_tools(), mode_override="mcp_client")
    assert result["operator_surface_contract"]["schema_parity"] == {
        "status": "not_supplied",
        "checked_tools": [],
        "drift": [],
    }


def test_manifest_rejects_non_object_client_schema() -> None:
    with pytest.raises(ValueError, match="client_visible_schemas"):
        build_manifest(
            _tools(),
            mode_override="mcp_client",
            client_visible_schemas={"gitea_push_verified_commit": ["not", "an", "object"]},
        )


def test_parameter_type_change_changes_toolset_hash() -> None:
    from mcp.server.fastmcp import FastMCP

    app = FastMCP("parity-type-hash")

    @app.tool()
    def typed_tool(value: int) -> str:
        return str(value)

    hash_before = compute_toolset_hash(app)
    tool = app._tool_manager.get_tool("typed_tool")
    assert tool is not None
    parameters = dict(tool.parameters or {})
    parameters["properties"] = {"value": {"type": "string"}}
    tool.parameters = parameters
    assert compute_toolset_hash(app) != hash_before


def test_live_manifest_include_schemas_matches_live_registry() -> None:
    with patch.dict(
        os.environ,
        {"MCP_GATEWAY_TOOL_MODE": "mcp_client_write", "MCP_CLIENT_SAFE_MODE": "true"},
        clear=False,
    ):
        import examples.mcp_server.server as srv

        importlib.reload(srv)
        response = srv.gateway_tools_manifest(include_schemas=True, include_descriptions=False)
        assert response["ok"] is True
        live = {t.name: t for t in srv.mcp._tool_manager.list_tools()}
        assert live, "live registry must not be empty"
        for entry in response["result"]["tools"]:
            assert entry["input_schema"] == live[entry["name"]].parameters


def test_live_manifest_detects_client_schema_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    with patch.dict(
        os.environ,
        {"MCP_GATEWAY_TOOL_MODE": "mcp_client_write", "MCP_CLIENT_SAFE_MODE": "true"},
        clear=False,
    ):
        import examples.mcp_server.server as srv

        importlib.reload(srv)
        monkeypatch.setattr(srv, "_current_mcp_lifecycle_owner", lambda: object())
        monkeypatch.setattr(srv, "_current_auth_reuse_key", lambda: "auth")
        monkeypatch.setattr(srv, "compute_toolset_hash", lambda _mcp: "hash")
        tool_name = next(
            name
            for name, tool in srv.mcp._tool_manager._tools.items()
            if (tool.parameters or {}).get("properties")
        )
        server_schema = srv.mcp._tool_manager.get_tool(tool_name).parameters
        assert server_schema is not None and server_schema.get("properties")
        client_schema = {
            "type": "object",
            "properties": {
                name: spec
                for name, spec in server_schema["properties"].items()
                if name != sorted(server_schema["properties"])[0]
            },
            "required": server_schema.get("required", []),
        }
        response = srv.gateway_tools_manifest(
            client_visible_schemas={tool_name: client_schema},
            include_descriptions=False,
        )
        assert response["ok"] is True
        parity = response["result"]["operator_surface_contract"]["schema_parity"]
        assert parity["status"] == "drift"
        assert parity["drift"][0]["tool"] == tool_name
        assert parity["drift"][0]["field"] == "missing_in_client"


def _chunked_server_tools() -> list[SchemaTool]:
    return [
        SchemaTool("alpha_tool", {"type": "object", "properties": {"x": {"type": "string"}}}),
        SchemaTool("beta_tool", {"type": "object", "properties": {"y": {"type": "integer"}}}),
        SchemaTool("gamma_tool", {"type": "object", "properties": {"z": {"type": "boolean"}}}),
    ]


def _chunked_client_schemas() -> dict[str, Any]:
    return {tool.name: tool.parameters for tool in _chunked_server_tools()}


def test_record_client_visible_schemas_merges_chunks_and_reaches_ok() -> None:
    owner = object()
    schemas = _chunked_client_schemas()
    first = record_client_visible_schemas(
        owner, "auth", "hash-a", {"alpha_tool": schemas["alpha_tool"]}
    )
    assert first == {"alpha_tool": schemas["alpha_tool"]}
    second = record_client_visible_schemas(
        owner,
        "auth",
        "hash-a",
        {"beta_tool": schemas["beta_tool"], "gamma_tool": schemas["gamma_tool"]},
    )
    assert second == schemas
    assert load_accumulated_client_visible_schemas(owner, "auth", "hash-a") == schemas
    server = {tool.name: tool.parameters for tool in _chunked_server_tools()}
    assert schema_parity_report(
        server, load_accumulated_client_visible_schemas(owner, "auth", "hash-a")
    ) == {
        "status": "ok",
        "checked_tools": ["alpha_tool", "beta_tool", "gamma_tool"],
        "drift": [],
    }
    # A mismatched load returns None and evicts the stale entry.
    assert load_accumulated_client_visible_schemas(owner, "auth", "hash-b") is None
    assert load_accumulated_client_visible_schemas(owner, "auth", "hash-a") is None


def test_record_client_visible_schemas_chunked_drift_is_reported() -> None:
    owner = object()
    schemas = _chunked_client_schemas()
    drifted = {"type": "object", "properties": {"y": {"type": "string"}}}
    record_client_visible_schemas(owner, "auth", "hash-a", {"alpha_tool": schemas["alpha_tool"]})
    accumulated = record_client_visible_schemas(
        owner, "auth", "hash-a", {"beta_tool": drifted, "gamma_tool": schemas["gamma_tool"]}
    )
    server = {tool.name: tool.parameters for tool in _chunked_server_tools()}
    report = schema_parity_report(server, accumulated)
    assert report["status"] == "drift"
    assert report["drift"] == [
        {
            "tool": "beta_tool",
            "parameter": "y",
            "field": "type",
            "server": ["integer"],
            "client": ["string"],
        }
    ]


def test_record_client_visible_schemas_missing_tool_stays_unknown() -> None:
    owner = object()
    schemas = _chunked_client_schemas()
    accumulated = record_client_visible_schemas(
        owner, "auth", "hash-a", {"alpha_tool": schemas["alpha_tool"]}
    )
    server = {tool.name: tool.parameters for tool in _chunked_server_tools()}
    report = schema_parity_report(server, accumulated)
    assert report["status"] == "unknown"
    assert report["checked_tools"] == ["alpha_tool"]
    assert report["unknown_tools"] == ["beta_tool", "gamma_tool"]


def test_record_client_visible_schemas_invalidated_on_toolset_hash_change() -> None:
    owner = object()
    schemas = _chunked_client_schemas()
    record_client_visible_schemas(owner, "auth", "hash-a", {"alpha_tool": schemas["alpha_tool"]})
    assert load_accumulated_client_visible_schemas(owner, "auth", "hash-a") is not None
    accumulated = record_client_visible_schemas(
        owner, "auth", "hash-b", {"beta_tool": schemas["beta_tool"]}
    )
    assert accumulated == {"beta_tool": schemas["beta_tool"]}
    assert load_accumulated_client_visible_schemas(owner, "auth", "hash-b") == accumulated
    # A mismatched load returns None and evicts the stale entry.
    assert load_accumulated_client_visible_schemas(owner, "auth", "hash-a") is None
    assert load_accumulated_client_visible_schemas(owner, "auth", "hash-b") is None


def test_record_client_visible_schemas_invalidated_on_auth_change() -> None:
    owner = object()
    schemas = _chunked_client_schemas()
    record_client_visible_schemas(owner, "auth-a", "hash", {"alpha_tool": schemas["alpha_tool"]})
    accumulated = record_client_visible_schemas(
        owner, "auth-b", "hash", {"beta_tool": schemas["beta_tool"]}
    )
    assert accumulated == {"beta_tool": schemas["beta_tool"]}
    assert load_accumulated_client_visible_schemas(owner, "auth-a", "hash") is None


def test_record_client_visible_schemas_clear_session_attestation_forgets_accumulated() -> None:
    owner = object()
    record_client_visible_schemas(
        owner, "auth", "hash", {"alpha_tool": _chunked_client_schemas()["alpha_tool"]}
    )
    clear_session_attestation(owner)
    assert load_accumulated_client_visible_schemas(owner, "auth", "hash") is None


def test_record_client_visible_schemas_accumulated_count_bound() -> None:
    owner = object()
    chunk = {
        f"tool_{i:03d}": {"type": "object", "properties": {}}
        for i in range(MAX_CLIENT_VISIBLE_SCHEMAS)
    }
    assert (
        len(record_client_visible_schemas(owner, "auth", "hash", chunk))
        == MAX_CLIENT_VISIBLE_SCHEMAS
    )
    with pytest.raises(ValueError, match="accumulated"):
        record_client_visible_schemas(
            owner, "auth", "hash", {"tool_extra": {"type": "object", "properties": {}}}
        )
    assert (
        len(load_accumulated_client_visible_schemas(owner, "auth", "hash") or {})
        == MAX_CLIENT_VISIBLE_SCHEMAS
    )


def test_per_call_schema_cap_still_rejects_oversized_chunk() -> None:
    big = {
        "type": "object",
        "properties": {
            "pad": {"type": "string", "description": "x" * (MAX_CLIENT_VISIBLE_SCHEMA_BYTES + 1)}
        },
    }
    with pytest.raises(ValueError, match="exceed"):
        normalize_client_visible_schemas({"big_tool": big})


def _padded_schema(pad_bytes: int) -> dict[str, Any]:
    """A schema whose repr is ~``pad_bytes`` bytes (description is canonical-non-key)."""

    return {
        "type": "object",
        "properties": {"pad": {"type": "string", "description": "x" * pad_bytes}},
    }


def test_normalize_accumulated_cap_accepts_above_per_call_limit() -> None:
    schemas = {"big_tool": _padded_schema(MAX_CLIENT_VISIBLE_SCHEMA_BYTES + 1)}
    with pytest.raises(ValueError, match="exceed"):
        normalize_client_visible_schemas(schemas)
    from examples.mcp_server.surface_parity import MAX_ACCUMULATED_CLIENT_VISIBLE_SCHEMA_BYTES

    assert (
        normalize_client_visible_schemas(
            schemas, max_bytes=MAX_ACCUMULATED_CLIENT_VISIBLE_SCHEMA_BYTES
        )
        == schemas
    )


def test_record_client_visible_schemas_deep_copies_caller_input_and_returns() -> None:
    owner = object()
    chunk = {"alpha_tool": _chunked_client_schemas()["alpha_tool"]}
    returned = record_client_visible_schemas(owner, "auth", "hash", chunk)
    chunk["alpha_tool"]["properties"]["x"]["type"] = "string"  # type: ignore[index]
    returned["alpha_tool"]["properties"]["x"]["type"] = "mutated"  # type: ignore[index]
    loaded = load_accumulated_client_visible_schemas(owner, "auth", "hash")
    assert loaded == {"alpha_tool": _chunked_client_schemas()["alpha_tool"]}
    assert loaded is not None
    assert loaded["alpha_tool"]["properties"]["x"]["type"] == "string"


def test_load_accumulated_evicts_stale_entry_on_hash_change_without_chunk() -> None:
    owner = object()
    record_client_visible_schemas(
        owner, "auth", "hash-a", {"alpha_tool": _chunked_client_schemas()["alpha_tool"]}
    )
    assert load_accumulated_client_visible_schemas(owner, "auth", "hash-b") is None
    from examples.mcp_server import surface_parity

    assert owner not in surface_parity._SESSION_SCHEMA_ATTESTATIONS


def _gateway_tools_manifest_chunked(
    monkeypatch: pytest.MonkeyPatch, **overrides: Any
) -> dict[str, Any]:
    import examples.mcp_server.server as srv

    importlib.reload(srv)
    owner = object()
    monkeypatch.setattr(srv, "_current_mcp_lifecycle_owner", lambda: owner)
    monkeypatch.setattr(srv, "_current_auth_reuse_key", lambda: "auth")
    hash_holder = {"value": "hash-a"}
    monkeypatch.setattr(srv, "compute_toolset_hash", lambda _mcp: hash_holder["value"])
    return (
        srv.gateway_tools_manifest(include_descriptions=False, **overrides),
        owner,
        hash_holder,
        srv,
    )


def test_gateway_tools_manifest_chunked_submission_reaches_ok(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response, owner, _hashes, srv = _gateway_tools_manifest_chunked(monkeypatch)
    assert response["ok"] is True
    live = {t.name: t for t in srv.mcp._tool_manager.list_tools()}
    names = sorted(live)
    assert names, "live registry must not be empty"
    first, rest = names[: len(names) // 2], names[len(names) // 2 :]
    first_response = srv.gateway_tools_manifest(
        client_visible_schemas={name: live[name].parameters for name in first},
        include_descriptions=False,
    )
    assert first_response["ok"] is True
    parity = first_response["result"]["operator_surface_contract"]["schema_parity"]
    assert parity["status"] == "unknown"
    assert parity["unknown_tools"] == rest
    second_response = srv.gateway_tools_manifest(
        client_visible_schemas={name: live[name].parameters for name in rest},
        include_descriptions=False,
    )
    assert second_response["ok"] is True
    parity = second_response["result"]["operator_surface_contract"]["schema_parity"]
    assert parity["status"] == "ok"
    assert parity["checked_tools"] == names
    assert parity["drift"] == []
    # A later schema-less call reuses the accumulated set.
    again = srv.gateway_tools_manifest(include_descriptions=False)
    assert again["result"]["operator_surface_contract"]["schema_parity"]["status"] == "ok"


def test_gateway_tools_manifest_chunked_drift_and_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    _response, _owner, _hashes, srv = _gateway_tools_manifest_chunked(monkeypatch)
    live = {t.name: t for t in srv.mcp._tool_manager.list_tools()}
    names = sorted(live)
    drifted_name = next(name for name in names if (live[name].parameters or {}).get("properties"))
    server_schema = live[drifted_name].parameters
    client_schema = {
        "type": "object",
        "properties": {
            name: spec
            for name, spec in server_schema["properties"].items()
            if name != sorted(server_schema["properties"])[0]
        },
        "required": server_schema.get("required", []),
    }
    first = srv.gateway_tools_manifest(
        client_visible_schemas={drifted_name: client_schema},
        include_descriptions=False,
    )
    assert first["ok"] is True
    parity = first["result"]["operator_surface_contract"]["schema_parity"]
    assert parity["status"] == "drift"
    assert parity["drift"][0]["tool"] == drifted_name
    assert parity["drift"][0]["field"] == "missing_in_client"


def test_gateway_tools_manifest_chunked_accumulation_invalidated_on_hash_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _response, _owner, hash_holder, srv = _gateway_tools_manifest_chunked(monkeypatch)
    live = {t.name: t for t in srv.mcp._tool_manager.list_tools()}
    names = sorted(live)
    first = srv.gateway_tools_manifest(
        client_visible_schemas={name: live[name].parameters for name in names[:2]},
        include_descriptions=False,
    )
    assert first["ok"] is True
    hash_holder["value"] = "hash-b"
    second = srv.gateway_tools_manifest(
        client_visible_schemas={name: live[name].parameters for name in names[2:4]},
        include_descriptions=False,
    )
    assert second["ok"] is True
    parity = second["result"]["operator_surface_contract"]["schema_parity"]
    assert parity["status"] == "unknown"
    assert parity["checked_tools"] == names[2:4]
    assert parity["unknown_tools"] == names[:2] + names[4:]


def test_gateway_tools_manifest_unbound_chunk_is_one_shot(monkeypatch: pytest.MonkeyPatch) -> None:
    import examples.mcp_server.server as srv

    importlib.reload(srv)
    monkeypatch.setattr(srv, "_current_mcp_lifecycle_owner", lambda: None)
    monkeypatch.setattr(srv, "_current_auth_reuse_key", lambda: "auth")
    monkeypatch.setattr(srv, "compute_toolset_hash", lambda _mcp: "hash")
    live = {t.name: t for t in srv.mcp._tool_manager.list_tools()}
    name = sorted(live)[0]
    first = srv.gateway_tools_manifest(
        client_visible_schemas={name: live[name].parameters},
        include_descriptions=False,
    )
    assert first["result"]["operator_surface_contract"]["schema_parity"]["checked_tools"] == [name]
    second = srv.gateway_tools_manifest(include_descriptions=False)
    assert second["result"]["operator_surface_contract"]["schema_parity"] == {
        "status": "not_supplied",
        "checked_tools": [],
        "drift": [],
    }


@pytest.mark.asyncio
async def test_protocol_tools_manifest_passes_client_catalog_toolset_hash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import examples.mcp_server.server as srv

    importlib.reload(srv)
    owner = object()

    class Session:
        async def send_tool_list_changed(self) -> None:
            pass

    monkeypatch.setattr(srv, "_current_mcp_lifecycle_owner", lambda: owner)
    monkeypatch.setattr(srv, "_current_mcp_session", lambda: Session())
    monkeypatch.setattr(srv, "_current_auth_reuse_key", lambda: "auth")
    monkeypatch.setattr(srv, "compute_toolset_hash", lambda _mcp: "sha256:" + "b" * 64)
    response = await srv._gateway_tools_manifest_protocol(
        client_catalog_toolset_hash="sha256:" + "b" * 64,
        include_descriptions=False,
    )
    assert response["ok"] is True
    refresh = response["result"]["operator_surface_contract"]["catalog_refresh"]
    assert refresh["catalog_state"] == "current"
    assert refresh["client_catalog_toolset_hash"] == "sha256:" + "b" * 64
    stale = await srv._gateway_tools_manifest_protocol(
        client_catalog_toolset_hash="sha256:" + "c" * 64,
        include_descriptions=False,
    )
    assert stale["ok"] is True
    assert (
        stale["result"]["operator_surface_contract"]["catalog_refresh"]["catalog_state"] == "stale"
    )


def _gateway_tools_manifest_oversized(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Any, Any, Any]:
    """Bind a session and pad live schemas so the accumulated total exceeds 64 KiB."""

    import examples.mcp_server.server as srv

    importlib.reload(srv)
    owner = object()
    monkeypatch.setattr(srv, "_current_mcp_lifecycle_owner", lambda: owner)
    monkeypatch.setattr(srv, "_current_auth_reuse_key", lambda: "auth")
    hash_holder = {"value": "hash-a"}
    monkeypatch.setattr(srv, "compute_toolset_hash", lambda _mcp: hash_holder["value"])
    live = {t.name: t for t in srv.mcp._tool_manager.list_tools()}
    assert live, "live registry must not be empty"
    # Pad each live schema with a description (canonical-non-key, so parity
    # stays "ok") until the accumulated repr total crosses the per-call cap.
    names = sorted(live)
    padded: dict[str, Any] = {}
    total = 0
    for name in names:
        schema = dict(live[name].parameters or {})
        padded[name] = schema
        total += len(repr(schema).encode())
    target = MAX_CLIENT_VISIBLE_SCHEMA_BYTES + 4096
    pad = max(0, target - total)
    if pad:
        first = padded[names[0]]
        first["description"] = "x" * pad
        total += len(repr(first).encode())
    assert total > MAX_CLIENT_VISIBLE_SCHEMA_BYTES
    return srv, owner, hash_holder, padded


def _submit_in_chunks(srv: Any, padded: dict[str, Any], chunk_bytes: int) -> list[dict[str, Any]]:
    """Submit ``padded`` in per-call chunks under the 64 KiB cap; return responses."""

    responses: list[dict[str, Any]] = []
    chunk: dict[str, Any] = {}
    size = 0
    for name in sorted(padded):
        schema = padded[name]
        entry_size = len(repr(schema).encode())
        if chunk and size + entry_size > chunk_bytes:
            responses.append(
                srv.gateway_tools_manifest(client_visible_schemas=chunk, include_descriptions=False)
            )
            chunk, size = {}, 0
        chunk[name] = schema
        size += entry_size
    if chunk:
        responses.append(
            srv.gateway_tools_manifest(client_visible_schemas=chunk, include_descriptions=False)
        )
    return responses


def test_gateway_tools_manifest_accumulated_over_per_call_cap_reaches_ok(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    srv, _owner, _hashes, padded = _gateway_tools_manifest_oversized(monkeypatch)
    responses = _submit_in_chunks(srv, padded, MAX_CLIENT_VISIBLE_SCHEMA_BYTES)
    assert len(responses) > 1, "test must actually submit multiple chunks"
    for response in responses:
        assert response["ok"] is True, response
    final = responses[-1]
    parity = final["result"]["operator_surface_contract"]["schema_parity"]
    assert parity["status"] == "ok"
    assert parity["checked_tools"] == sorted(padded)
    assert parity["drift"] == []
    # A schema-less call still reuses the >64 KiB accumulated set.
    again = srv.gateway_tools_manifest(include_descriptions=False)
    assert again["ok"] is True
    assert again["result"]["operator_surface_contract"]["schema_parity"]["status"] == "ok"


def test_gateway_tools_manifest_two_sessions_are_isolated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import examples.mcp_server.server as srv

    importlib.reload(srv)
    owners = {"owner-a": object(), "owner-b": object()}
    current = {"owner": "owner-a"}
    monkeypatch.setattr(srv, "_current_mcp_lifecycle_owner", lambda: owners[current["owner"]])
    monkeypatch.setattr(srv, "_current_auth_reuse_key", lambda: "auth")
    monkeypatch.setattr(srv, "compute_toolset_hash", lambda _mcp: "hash")
    live = {t.name: t for t in srv.mcp._tool_manager.list_tools()}
    names = sorted(live)
    assert len(names) >= 2
    current["owner"] = "owner-a"
    resp_a = srv.gateway_tools_manifest(
        client_visible_schemas={names[0]: live[names[0]].parameters},
        include_descriptions=False,
    )
    assert resp_a["ok"] is True
    current["owner"] = "owner-b"
    resp_b = srv.gateway_tools_manifest(
        client_visible_schemas={names[1]: live[names[1]].parameters},
        include_descriptions=False,
    )
    assert resp_b["ok"] is True
    parity_b = resp_b["result"]["operator_surface_contract"]["schema_parity"]
    assert parity_b["checked_tools"] == [names[1]]
    assert names[0] in parity_b["unknown_tools"]
    # Session A still sees only its own set.
    current["owner"] = "owner-a"
    resp_a2 = srv.gateway_tools_manifest(include_descriptions=False)
    parity_a = resp_a2["result"]["operator_surface_contract"]["schema_parity"]
    assert parity_a["checked_tools"] == [names[0]]
    assert names[1] in parity_a["unknown_tools"]


@pytest.mark.asyncio
async def test_protocol_tools_manifest_chunked_accumulation_over_per_call_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    srv, _owner, _hashes, padded = _gateway_tools_manifest_oversized(monkeypatch)

    class Session:
        async def send_tool_list_changed(self) -> None:
            pass

    monkeypatch.setattr(srv, "_current_mcp_session", lambda: Session())
    responses = []
    chunk: dict[str, Any] = {}
    size = 0
    for name in sorted(padded):
        schema = padded[name]
        entry_size = len(repr(schema).encode())
        if chunk and size + entry_size > MAX_CLIENT_VISIBLE_SCHEMA_BYTES:
            responses.append(
                await srv._gateway_tools_manifest_protocol(
                    client_visible_schemas=chunk, include_descriptions=False
                )
            )
            chunk, size = {}, 0
        chunk[name] = schema
        size += entry_size
    if chunk:
        responses.append(
            await srv._gateway_tools_manifest_protocol(
                client_visible_schemas=chunk, include_descriptions=False
            )
        )
    assert len(responses) > 1
    for response in responses:
        assert response["ok"] is True, response
    parity = responses[-1]["result"]["operator_surface_contract"]["schema_parity"]
    assert parity["status"] == "ok"
    assert parity["checked_tools"] == sorted(padded)


def test_live_manifest_rejects_malformed_client_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    with patch.dict(
        os.environ,
        {"MCP_GATEWAY_TOOL_MODE": "mcp_client_write", "MCP_CLIENT_SAFE_MODE": "true"},
        clear=False,
    ):
        import examples.mcp_server.server as srv

        importlib.reload(srv)
        monkeypatch.setattr(srv, "_current_mcp_lifecycle_owner", lambda: object())
        monkeypatch.setattr(srv, "_current_auth_reuse_key", lambda: "auth")
        monkeypatch.setattr(srv, "compute_toolset_hash", lambda _mcp: "hash")
        response = srv.gateway_tools_manifest(
            client_visible_schemas={"health": "not-a-schema"},  # type: ignore[dict-item]
            include_descriptions=False,
        )
        assert response["ok"] is False
        assert "error" in response
