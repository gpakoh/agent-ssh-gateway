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
    canonical_schema,
    diff_client_schemas,
    schema_parity_report,
)
from examples.mcp_server.tools_manifest import build_manifest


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
