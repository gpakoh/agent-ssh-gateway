"""MCP adapter contract for candidate-only atomic tree bootstrap."""

from __future__ import annotations

import os
from unittest.mock import patch

from examples.mcp_server.mcp_infra.adapters import workspace
from examples.mcp_server.tool_modes import (
    MCP_CLIENT_BLOCKED_TOOLS,
    TOOL_NAMES_BY_MODE,
    should_register_tool,
)
from examples.mcp_server.tool_scopes import get_required_scopes


def test_apply_tree_uses_manifest_and_never_returns_file_content() -> None:
    registry = object()
    core_result = {
        "project_id": "candidate",
        "destination": "bootstrap",
        "file_count": 1,
        "total_bytes": 6,
        "files": [{"path": "bootstrap/README.md", "size": 6, "sha256": "a" * 64}],
        "manifest_sha256": "b" * 64,
        "applied": False,
    }
    with (
        patch("app.config.settings.workspace_readonly", False),
        patch.object(workspace, "_server_workspace_registry", return_value=registry),
        patch.object(workspace, "_workspace_candidate_required", return_value=None),
        patch("app.workspace.tree.project_apply_tree", return_value=core_result) as core,
    ):
        result = workspace.gateway_workspace_apply_tree(
            project_id="candidate",
            destination="bootstrap",
            files={"README.md": "secret"},
            dry_run=True,
        )

    core.assert_called_once_with(
        project_id="candidate",
        destination="bootstrap",
        files={"README.md": "secret"},
        dry_run=True,
        expected_manifest_sha256=None,
        registry=registry,
    )
    assert result["ok"] is True
    assert "secret" not in str(result)
    assert result["result"]["manifest_sha256"] == "b" * 64


def test_apply_tree_requires_exact_manifest_before_registry_access() -> None:
    with (
        patch("app.config.settings.workspace_readonly", False),
        patch.object(
            workspace, "_server_workspace_registry",
            side_effect=AssertionError("registry must not be accessed"),
        ) as registry,
    ):
        result = workspace.gateway_workspace_apply_tree(
            project_id="candidate",
            destination="bootstrap",
            files={"README.md": "text"},
            dry_run=False,
        )

    registry.assert_not_called()
    assert result["ok"] is False
    assert result["error"]["code"] == "INVALID_INPUT"
    assert result["error"]["details"] == {"field": "expected_manifest_sha256"}


def test_apply_tree_rejects_bad_destination_before_registry_access() -> None:
    for destination in ("", "../escape", "nested/tree", ".", "name/."):
        with (
            patch("app.config.settings.workspace_readonly", False),
            patch.object(
                workspace, "_server_workspace_registry",
                side_effect=AssertionError("registry must not be accessed"),
            ) as registry,
        ):
            result = workspace.gateway_workspace_apply_tree(
                project_id="candidate",
                destination=destination,
                files={"README.md": "text"},
            )
        registry.assert_not_called()
        assert result["ok"] is False
        assert result["error"]["code"] == "INVALID_INPUT"


def test_apply_tree_rejects_invalid_manifest_before_registry_access() -> None:
    cases = [
        ("bootstrap", {"../escape": "x"}, "files"),
        ("bootstrap", {"src//a": "x"}, "files"),
        ("bootstrap", {"src/.mcp-tree-probe/a": "x"}, "files"),
        ("bootstrap", {"a": "x", "a/b": "y"}, "files"),
        ("bootstrap", {"a": "x\x00"}, "files"),
        ("bootstrap", {"a": "\ud800"}, "files"),
        ("bootstrap", {"a": "é" * 500_001}, "files"),
        ("bootstrap", {str(i): "x" * 1_000_000 for i in range(5)}, "files"),
        (".mcp-tree-probe", {"a": "x"}, "destination"),
        ("invalid name", {"a": "x"}, "destination"),
    ]
    for destination, files, field in cases:
        with (
            patch("app.config.settings.workspace_readonly", False),
            patch.object(
                workspace, "_server_workspace_registry",
                side_effect=AssertionError("registry must not be accessed"),
            ) as registry,
        ):
            result = workspace.gateway_workspace_apply_tree(
                project_id="candidate", destination=destination, files=files,
            )
        registry.assert_not_called()
        assert result["ok"] is False
        assert result["error"]["code"] == "INVALID_INPUT"
        assert result["error"]["details"] == {"field": field}
        assert "registry must not be accessed" not in str(result)


def test_apply_tree_readonly_mode_never_accesses_registry() -> None:
    with (
        patch("app.config.settings.workspace_readonly", True),
        patch.object(
            workspace, "_server_workspace_registry",
            side_effect=AssertionError("registry must not be accessed"),
        ) as registry,
    ):
        result = workspace.gateway_workspace_apply_tree(
            project_id="candidate",
            destination="bootstrap",
            files={"README.md": "text"},
        )

    registry.assert_not_called()
    assert result["ok"] is False
    assert result["error"]["code"] == "WORKSPACE_READONLY"


def test_apply_tree_forwards_exact_manifest_and_candidate_gate() -> None:
    registry = object()
    gate_error = {"ok": False, "error": {"code": "CANDIDATE_REQUIRED"}}
    digest = "c" * 64
    with (
        patch("app.config.settings.workspace_readonly", False),
        patch.object(workspace, "_server_workspace_registry", return_value=registry),
        patch.object(workspace, "_workspace_candidate_required", return_value=None),
        patch("app.workspace.tree.project_apply_tree", return_value={"applied": True}) as core,
    ):
        result = workspace.gateway_workspace_apply_tree(
            project_id="candidate",
            destination="bootstrap",
            files={"README.md": "text"},
            dry_run=False,
            expected_manifest_sha256=digest,
        )
    assert result["ok"] is True
    core.assert_called_once_with(
        project_id="candidate",
        destination="bootstrap",
        files={"README.md": "text"},
        dry_run=False,
        expected_manifest_sha256=digest,
        registry=registry,
    )

    with (
        patch("app.config.settings.workspace_readonly", False),
        patch.object(workspace, "_server_workspace_registry", return_value=registry),
        patch.object(workspace, "_workspace_candidate_required", return_value=gate_error),
        patch("app.workspace.tree.project_apply_tree") as core,
    ):
        result = workspace.gateway_workspace_apply_tree(
            project_id="source",
            destination="bootstrap",
            files={"README.md": "text"},
            dry_run=True,
        )
    assert result is gate_error
    core.assert_not_called()


def test_apply_tree_is_scoped_and_hidden_from_safe_mcp_client() -> None:
    tool = "workspace_apply_tree"
    assert get_required_scopes(tool) == ["mcp:project"]
    assert tool in MCP_CLIENT_BLOCKED_TOOLS
    assert tool in TOOL_NAMES_BY_MODE["standard"]
    assert tool in TOOL_NAMES_BY_MODE["full"]
    assert tool in TOOL_NAMES_BY_MODE["mcp_client"]
    assert tool in TOOL_NAMES_BY_MODE["mcp_client_write"]
    previous = os.environ.get("MCP_CLIENT_SAFE_MODE")
    try:
        os.environ["MCP_CLIENT_SAFE_MODE"] = "true"
        assert not should_register_tool(tool, "mcp_client")
        assert should_register_tool(tool, "mcp_client_write")
    finally:
        if previous is None:
            os.environ.pop("MCP_CLIENT_SAFE_MODE", None)
        else:
            os.environ["MCP_CLIENT_SAFE_MODE"] = previous
