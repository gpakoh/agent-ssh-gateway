"""Tests for MCP workspace preview/verify tools and safe param wiring.

Architecture
============
- **POSIX-safe tests** (sections 1-3): use ``tool_modes.py`` and
  ``tool_scopes.py`` directly — no server.py import.  Run on any OS
  including Windows CI runners.
- **Server-runtime tests** (section 4+): import ``server.py`` which pulls
  ``fcntl`` / asyncio / paramiko.  Gated with ``@requires_server`` so
  the full suite skips cleanly when POSIX deps are unavailable.
"""

from __future__ import annotations

import ast
import errno
import importlib
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

EXAMPLES_DIR = Path(__file__).resolve().parents[1] / "examples"
MCP_SERVER_DIR = EXAMPLES_DIR / "mcp_server"
sys.path.insert(0, str(MCP_SERVER_DIR))
sys.path.insert(0, str(EXAMPLES_DIR.parent))

# ── POSIX gate ──────────────────────────────────────────────────

_HAS_SERVER_DEPS = True
try:
    import fcntl  # noqa: F401
except ImportError:
    _HAS_SERVER_DEPS = False

requires_server = pytest.mark.skipif(
    not _HAS_SERVER_DEPS,
    reason="server.py requires fcntl (POSIX-only); skipped on Windows/CI",
)

# ── Fixture ─────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _set_auth_mode():
    with patch.dict(
        os.environ,
        {"MCP_AUTH_MODE": "oauth", "MCP_GATEWAY_TOOL_MODE": "mcp_client"},
        clear=False,
    ):
        yield


# ── Tool name constants ─────────────────────────────────────────

ALL_PREVIEW_TOOLS: list[str] = [
    "workspace_preview_write",
    "workspace_preview_edit",
    "workspace_preview_patch",
    "workspace_verify",
]

ALL_WRITE_TOOLS: list[str] = [
    "workspace_file_write",
    "workspace_file_edit",
    "workspace_apply_patch",
]

ALL_WORKSPACE_TOOLS: list[str] = ALL_WRITE_TOOLS + ALL_PREVIEW_TOOLS

ALL_MODES: list[str] = ["minimal", "standard", "full", "mcp_client"]

# ── Source-level parse of tool_modes.py (no import needed) ──────


def _parse_tool_modes() -> dict[str, set[str]]:
    """Parse TOOL_NAMES_BY_MODE from tool_modes.py via AST — zero imports."""
    src = (MCP_SERVER_DIR / "tool_modes.py").read_text()
    tree = ast.parse(src)
    result: dict[str, set[str]] = {}
    for node in ast.walk(tree):
        # Handle both `X = { ... }` (Assign) and `X: type = { ... }` (AnnAssign)
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == "TOOL_NAMES_BY_MODE":
            if not isinstance(node.value, ast.Dict):
                continue
            for key, val in zip(node.value.keys, node.value.values, strict=False):
                if not isinstance(key, ast.Constant) or not isinstance(val, ast.Set):
                    continue
                tools = {e.value for e in val.elts if isinstance(e, ast.Constant)}
                result[str(key.value)] = tools
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if not isinstance(target, ast.Name) or target.id != "TOOL_NAMES_BY_MODE":
                    continue
                if not isinstance(node.value, ast.Dict):
                    continue
                for key, val in zip(node.value.keys, node.value.values, strict=False):
                    if not isinstance(key, ast.Constant) or not isinstance(val, ast.Set):
                        continue
                    tools = {e.value for e in val.elts if isinstance(e, ast.Constant)}
                    result[str(key.value)] = tools
    return result


_PARSED_MODES: dict[str, set[str]] | None = None


def _get_parsed_modes() -> dict[str, set[str]]:
    global _PARSED_MODES
    if _PARSED_MODES is None:
        _PARSED_MODES = _parse_tool_modes()
    return _PARSED_MODES


# ════════════════════════════════════════════════════════════════
# Section 1: Mode availability  (POSIX-safe — tool_modes.py only)
# ════════════════════════════════════════════════════════════════


def test_mcp_client_mode_includes_preview_tools():
    """mcp_client mode must include preview/verify tools."""
    import examples.mcp_server.tool_modes as tm
    importlib.reload(tm)
    for name in ALL_PREVIEW_TOOLS:
        assert tm.should_register_tool(name, "mcp_client"), f"{name!r} missing from mcp_client"


def test_mcp_client_mode_includes_write_tools():
    """mcp_client mode includes write tools when MCP_CLIENT_SAFE_MODE is off.

    They remain in MCP_CLIENT_BLOCKED_TOOLS, so enabling safe mode still
    filters them out — see test_safe_mode_on_blocks_workspace_write in
    test_mcp_tool_modes.py.
    """
    import examples.mcp_server.tool_modes as tm
    importlib.reload(tm)
    for name in ALL_WRITE_TOOLS:
        assert tm.should_register_tool(name, "mcp_client"), f"{name!r} missing from mcp_client"


def test_standard_mode_includes_all_workspace():
    """standard mode must include all 7 workspace tools."""
    import examples.mcp_server.tool_modes as tm
    importlib.reload(tm)
    for name in ALL_WORKSPACE_TOOLS:
        assert tm.should_register_tool(name, "standard"), f"{name!r} missing from standard"


def test_full_mode_includes_all_workspace():
    """full mode must include all 7 workspace tools."""
    import examples.mcp_server.tool_modes as tm
    importlib.reload(tm)
    for name in ALL_WORKSPACE_TOOLS:
        assert tm.should_register_tool(name, "full"), f"{name!r} missing from full"


def test_minimal_mode_excludes_all_workspace():
    """minimal mode must NOT include any workspace tools."""
    import examples.mcp_server.tool_modes as tm
    importlib.reload(tm)
    for name in ALL_WORKSPACE_TOOLS:
        assert not tm.should_register_tool(name, "minimal"), f"{name!r} in minimal but shouldn't be"


def test_should_register_tool_all_modes():
    """should_register_tool() must return correct bool for every mode."""
    import examples.mcp_server.tool_modes as tm
    importlib.reload(tm)
    for mode in ALL_MODES:
        for name in ALL_WORKSPACE_TOOLS:
            expected = name in _get_parsed_modes().get(mode, set())
            actual = tm.should_register_tool(name, mode)
            assert actual == expected, (
                f"should_register_tool({name!r}, {mode!r}) = {actual}, expected {expected}"
            )


# ════════════════════════════════════════════════════════════════
# Section 2: Scope enforcement  (POSIX-safe — tool_scopes.py)
# ════════════════════════════════════════════════════════════════


def test_preview_tools_require_mcp_project():
    """Each preview/verify tool must require mcp:project scope."""
    from examples.mcp_server.tool_scopes import TOOL_SCOPES
    for name in ALL_PREVIEW_TOOLS:
        assert name in TOOL_SCOPES, f"{name!r} not in TOOL_SCOPES"
        assert "mcp:project" in TOOL_SCOPES[name]


def test_preview_tools_reject_readonly_scope():
    """Tools must not be callable with only mcp:read scope."""
    from examples.mcp_server.tool_scopes import has_required_scope
    for name in ALL_PREVIEW_TOOLS:
        assert not has_required_scope(["mcp:read"], name)


def test_write_tools_have_project_scope():
    """Write tools must still require mcp:project scope."""
    from examples.mcp_server.tool_scopes import TOOL_SCOPES
    for name in ALL_WRITE_TOOLS:
        assert "mcp:project" in TOOL_SCOPES[name]


# ════════════════════════════════════════════════════════════════
# Section 3: Source-level parse  (POSIX-safe — AST, no imports)
# ════════════════════════════════════════════════════════════════


def test_source_parse_finds_all_modes():
    """tool_modes.py source must define all 4 modes with correct workspace tools."""
    parsed = _get_parsed_modes()
    for mode in ALL_MODES:
        assert mode in parsed, f"mode {mode!r} not found in tool_modes.py source"
    for mode in ("standard", "full"):
        for name in ALL_WORKSPACE_TOOLS:
            assert name in parsed[mode], f"{name!r} missing from {mode} in source"
    for name in ALL_WORKSPACE_TOOLS:
        assert name in parsed["mcp_client"], f"{name!r} missing from mcp_client in source"
    for name in ALL_WORKSPACE_TOOLS:
        assert name not in parsed["minimal"], f"{name!r} in minimal source but shouldn't be"


# ════════════════════════════════════════════════════════════════
# Section 4: Safe param wiring  (requires server.py — POSIX-only)
# ════════════════════════════════════════════════════════════════


@requires_server
def test_write_no_receipt_by_default():
    """workspace_file_write without safe returns no receipt."""
    mock_result = {
        "project_id": "p",
        "path": "f.txt",
        "size": 3,
        "encoding": "utf-8",
    }
    with patch(
        "examples.mcp_server.server._get_workspace_registry"
    ) as mock_reg, patch(
        "app.workspace.edit.project_file_write",
        return_value=mock_result,
    ) as mock_fn:
        mock_reg.return_value = MagicMock()
        from examples.mcp_server.server import gateway_workspace_file_write

        result = gateway_workspace_file_write(
            project_id="p",
            relative_path="f.txt",
            content="abc",
        )
    mock_fn.assert_called_once()
    call_kwargs = mock_fn.call_args
    assert call_kwargs[1].get("safe", False) is False or "safe" not in call_kwargs[1]
    assert "receipt" not in result["result"]


@requires_server
def test_write_create_parents_passes_through():
    mock_result = {
        "project_id": "p",
        "path": "nested/f.txt",
        "size": 3,
        "encoding": "utf-8",
        "parent_creation": {
            "requested": True,
            "created": ["nested"],
            "verified": True,
        },
    }
    with patch(
        "examples.mcp_server.server._get_workspace_registry"
    ) as mock_reg, patch(
        "app.workspace.edit.project_file_write",
        return_value=mock_result,
    ) as mock_fn:
        mock_reg.return_value = MagicMock()
        from examples.mcp_server.server import gateway_workspace_file_write

        result = gateway_workspace_file_write(
            project_id="p",
            relative_path="nested/f.txt",
            content="abc",
            create_parents=True,
        )
    assert result["ok"] is True
    assert mock_fn.call_args.kwargs["create_parents"] is True
    assert result["result"]["parent_creation"]["verified"] is True


@requires_server
def test_edit_no_receipt_by_default():
    """workspace_file_edit without safe returns no receipt."""
    mock_result = {
        "project_id": "p",
        "path": "f.txt",
        "size": 3,
        "replaced": True,
    }
    with patch(
        "examples.mcp_server.server._get_workspace_registry"
    ) as mock_reg, patch(
        "app.workspace.edit.project_file_edit",
        return_value=mock_result,
    ) as mock_fn:
        mock_reg.return_value = MagicMock()
        from examples.mcp_server.server import gateway_workspace_file_edit

        result = gateway_workspace_file_edit(
            project_id="p",
            relative_path="f.txt",
            old_string="old",
            new_string="new",
        )
    mock_fn.assert_called_once()
    assert "receipt" not in result["result"]


@requires_server
def test_patch_no_receipt_by_default():
    """workspace_apply_patch without safe returns no receipt."""
    mock_result = {
        "project_id": "p",
        "path": "f.txt",
        "applied": True,
    }
    with patch(
        "examples.mcp_server.server._get_workspace_registry"
    ) as mock_reg, patch(
        "app.workspace.edit.project_apply_patch",
        return_value=mock_result,
    ) as mock_fn:
        mock_reg.return_value = MagicMock()
        from examples.mcp_server.server import gateway_workspace_apply_patch

        result = gateway_workspace_apply_patch(
            project_id="p",
            relative_path="f.txt",
            patch="--- a/f\n+++ b/f\n",
        )
    mock_fn.assert_called_once()
    assert "receipt" not in result["result"]


# ── safe=true with receipt ──────────────────────────────────────


@requires_server
def test_write_safe_true_passes_safe():
    """workspace_file_write with safe=True passes safe to core function."""
    mock_result = {
        "project_id": "p",
        "path": "f.txt",
        "size": 3,
        "encoding": "utf-8",
        "receipt": {"id": "rcpt_abc123", "operation": "write"},
    }
    with patch(
        "examples.mcp_server.server._get_workspace_registry"
    ) as mock_reg, patch(
        "app.workspace.edit.project_file_write",
        return_value=mock_result,
    ) as mock_fn:
        mock_reg.return_value = MagicMock()
        from examples.mcp_server.server import gateway_workspace_file_write

        result = gateway_workspace_file_write(
            project_id="p",
            relative_path="f.txt",
            content="abc",
            safe=True,
        )
    mock_fn.assert_called_once()
    call_kwargs = mock_fn.call_args
    assert call_kwargs[1].get("safe") is True
    assert "receipt" in result["result"]


@requires_server
def test_edit_safe_true_passes_safe():
    """workspace_file_edit with safe=True passes safe to core function."""
    mock_result = {
        "project_id": "p",
        "path": "f.txt",
        "replaced": True,
        "receipt": {"id": "rcpt_def456", "operation": "edit"},
    }
    with patch(
        "examples.mcp_server.server._get_workspace_registry"
    ) as mock_reg, patch(
        "app.workspace.edit.project_file_edit",
        return_value=mock_result,
    ) as mock_fn:
        mock_reg.return_value = MagicMock()
        from examples.mcp_server.server import gateway_workspace_file_edit

        result = gateway_workspace_file_edit(
            project_id="p",
            relative_path="f.txt",
            old_string="old",
            new_string="new",
            safe=True,
        )
    mock_fn.assert_called_once()
    call_kwargs = mock_fn.call_args
    assert call_kwargs[1].get("safe") is True
    assert "receipt" in result["result"]


@requires_server
def test_patch_safe_true_passes_safe():
    """workspace_apply_patch with safe=True passes safe to core function."""
    mock_result = {
        "project_id": "p",
        "path": "f.txt",
        "applied": True,
        "receipt": {"id": "rcpt_ghi789", "operation": "patch"},
    }
    with patch(
        "examples.mcp_server.server._get_workspace_registry"
    ) as mock_reg, patch(
        "app.workspace.edit.project_apply_patch",
        return_value=mock_result,
    ) as mock_fn:
        mock_reg.return_value = MagicMock()
        from examples.mcp_server.server import gateway_workspace_apply_patch

        result = gateway_workspace_apply_patch(
            project_id="p",
            relative_path="f.txt",
            patch="--- a/f\n+++ b/f\n",
            safe=True,
        )
    mock_fn.assert_called_once()
    call_kwargs = mock_fn.call_args
    assert call_kwargs[1].get("safe") is True
    assert "receipt" in result["result"]


# ── Preview tools do not mutate ─────────────────────────────────


@requires_server
def test_preview_write_no_disk_mutation():
    """workspace_preview_write calls preview function, not edit function."""
    mock_result = {
        "project_id": "p",
        "path": "f.txt",
        "changed": True,
        "diff": "--- a/f.txt\n+++ b/f.txt\n@@ -1 +1 @@\n-old\n+new",
        "before_hash": "sha256:aaa",
        "after_hash": "sha256:bbb",
    }
    with patch(
        "examples.mcp_server.server._get_workspace_registry"
    ) as mock_reg, patch(
        "app.workspace.preview.project_file_preview_write",
        return_value=mock_result,
    ) as mock_preview, patch(
        "app.workspace.edit.project_file_write",
    ) as mock_edit:
        mock_reg.return_value = MagicMock()
        from examples.mcp_server.server import gateway_workspace_preview_write

        result = gateway_workspace_preview_write(
            project_id="p",
            relative_path="f.txt",
            content="new",
        )
    mock_preview.assert_called_once()
    mock_edit.assert_not_called()
    assert result["result"]["changed"] is True
    assert "diff" in result["result"]
    assert "before_hash" in result["result"]
    assert "after_hash" in result["result"]


@requires_server
def test_preview_edit_no_disk_mutation():
    """workspace_preview_edit calls preview function, not edit function."""
    mock_result = {
        "project_id": "p",
        "path": "f.txt",
        "changed": True,
        "replaced": True,
        "diff": "--- a/f.txt\n+++ b/f.txt",
    }
    with patch(
        "examples.mcp_server.server._get_workspace_registry"
    ) as mock_reg, patch(
        "app.workspace.preview.project_file_preview_edit",
        return_value=mock_result,
    ) as mock_preview, patch(
        "app.workspace.edit.project_file_edit",
    ) as mock_edit:
        mock_reg.return_value = MagicMock()
        from examples.mcp_server.server import gateway_workspace_preview_edit

        result = gateway_workspace_preview_edit(
            project_id="p",
            relative_path="f.txt",
            old_string="old",
            new_string="new",
        )
    mock_preview.assert_called_once()
    mock_edit.assert_not_called()
    assert result["result"]["changed"] is True
    assert result["result"]["replaced"] is True


@requires_server
def test_preview_patch_no_disk_mutation():
    """workspace_preview_patch calls preview function, not edit function."""
    mock_result = {
        "project_id": "p",
        "path": "f.txt",
        "changed": True,
        "applied": True,
        "diff": "--- a/f.txt\n+++ b/f.txt",
    }
    with patch(
        "examples.mcp_server.server._get_workspace_registry"
    ) as mock_reg, patch(
        "app.workspace.preview.project_file_preview_patch",
        return_value=mock_result,
    ) as mock_preview, patch(
        "app.workspace.edit.project_apply_patch",
    ) as mock_edit:
        mock_reg.return_value = MagicMock()
        from examples.mcp_server.server import gateway_workspace_preview_patch

        result = gateway_workspace_preview_patch(
            project_id="p",
            relative_path="f.txt",
            patch="--- a/f\n+++ b/f\n",
        )
    mock_preview.assert_called_once()
    mock_edit.assert_not_called()
    assert result["result"]["applied"] is True


# ── Verify returns matches/current_hash/file_exists ─────────────


@requires_server
def test_verify_match():
    """workspace_verify returns matches=True when hash matches."""
    mock_result = {
        "project_id": "p",
        "path": "f.txt",
        "matches": True,
        "current_hash": "sha256:abc123",
        "file_exists": True,
        "size_bytes": 17,
    }
    with patch(
        "examples.mcp_server.server._get_workspace_registry"
    ) as mock_reg, patch(
        "app.workspace.preview.project_file_verify",
        return_value=mock_result,
    ):
        mock_reg.return_value = MagicMock()
        from examples.mcp_server.server import gateway_workspace_verify

        result = gateway_workspace_verify(
            project_id="p",
            relative_path="f.txt",
            expected_hash="sha256:abc123",
        )
    assert result["result"]["matches"] is True
    assert result["result"]["current_hash"] == "sha256:abc123"
    assert result["result"]["file_exists"] is True
    assert result["result"]["size_bytes"] == 17


@requires_server
def test_verify_mismatch():
    """workspace_verify returns matches=False when hash differs."""
    mock_result = {
        "project_id": "p",
        "path": "f.txt",
        "matches": False,
        "current_hash": "sha256:xyz789",
        "file_exists": True,
    }
    with patch(
        "examples.mcp_server.server._get_workspace_registry"
    ) as mock_reg, patch(
        "app.workspace.preview.project_file_verify",
        return_value=mock_result,
    ):
        mock_reg.return_value = MagicMock()
        from examples.mcp_server.server import gateway_workspace_verify

        result = gateway_workspace_verify(
            project_id="p",
            relative_path="f.txt",
            expected_hash="sha256:abc123",
        )
    assert result["result"]["matches"] is False
    assert result["result"]["current_hash"] == "sha256:xyz789"


@requires_server
def test_verify_file_not_found():
    """workspace_verify returns file_exists=False for missing file."""
    mock_result = {
        "project_id": "p",
        "path": "missing.txt",
        "matches": False,
        "current_hash": None,
        "file_exists": False,
    }
    with patch(
        "examples.mcp_server.server._get_workspace_registry"
    ) as mock_reg, patch(
        "app.workspace.preview.project_file_verify",
        return_value=mock_result,
    ):
        mock_reg.return_value = MagicMock()
        from examples.mcp_server.server import gateway_workspace_verify

        result = gateway_workspace_verify(
            project_id="p",
            relative_path="missing.txt",
            expected_hash="sha256:abc",
        )
    assert result["result"]["matches"] is False
    assert result["result"]["current_hash"] is None
    assert result["result"]["file_exists"] is False


# ── Error handling ──────────────────────────────────────────────


@requires_server
def test_preview_write_error_returns_tool_error():
    """workspace_preview_write returns tool_error on exception."""
    with patch(
        "examples.mcp_server.server._get_workspace_registry"
    ) as mock_reg, patch(
        "app.workspace.preview.project_file_preview_write",
        side_effect=RuntimeError("permission denied"),
    ):
        mock_reg.return_value = MagicMock()
        from examples.mcp_server.server import gateway_workspace_preview_write

        result = gateway_workspace_preview_write(
            project_id="p",
            relative_path="f.txt",
            content="x",
        )
    assert result["error"]["code"] == "TOOL_EXECUTION_FAILED"
    assert "permission denied" in result["error"]["message"]


@requires_server
def test_verify_error_returns_tool_error():
    """workspace_verify returns tool_error on exception."""
    with patch(
        "examples.mcp_server.server._get_workspace_registry"
    ) as mock_reg, patch(
        "app.workspace.preview.project_file_verify",
        side_effect=ValueError("bad hash format"),
    ):
        mock_reg.return_value = MagicMock()
        from examples.mcp_server.server import gateway_workspace_verify

        result = gateway_workspace_verify(
            project_id="p",
            relative_path="f.txt",
            expected_hash="not-a-hash",
        )
    assert result["error"]["code"] == "TOOL_EXECUTION_FAILED"
    assert "bad hash format" in result["error"]["message"]


@requires_server
def test_write_safe_error_returns_tool_error():
    """workspace_file_write with safe=True returns tool_error on exception."""
    with patch(
        "examples.mcp_server.server._get_workspace_registry"
    ) as mock_reg, patch(
        "app.workspace.edit.project_file_write",
        side_effect=OSError("disk full"),
    ):
        mock_reg.return_value = MagicMock()
        from examples.mcp_server.server import gateway_workspace_file_write

        result = gateway_workspace_file_write(
            project_id="p",
            relative_path="f.txt",
            content="x",
            safe=True,
        )
    assert result["error"]["code"] == "TOOL_EXECUTION_FAILED"
    assert "disk full" in result["error"]["message"]


@requires_server
def test_write_missing_parent_returns_typed_diagnostic():
    from app.workspace.edit import ParentMissingError

    with patch(
        "examples.mcp_server.server._get_workspace_registry"
    ) as mock_reg, patch(
        "app.workspace.edit.project_file_write",
        side_effect=ParentMissingError("Parent directory does not exist"),
    ):
        mock_reg.return_value = MagicMock()
        from examples.mcp_server.server import gateway_workspace_file_write

        result = gateway_workspace_file_write(
            project_id="p",
            relative_path="nested/f.txt",
            content="x",
        )
    assert result["ok"] is False
    assert result["error"]["code"] == "PARENT_MISSING"
    assert result["error"]["retryable"] is False
    assert "create_parents=true" in result["error"]["hint"]


@requires_server
@pytest.mark.parametrize(
    ("tool_name", "patched_function", "call_kwargs"),
    [
        (
            "workspace_file_write",
            "app.workspace.edit.project_file_write",
            {"project_id": "p", "relative_path": "f.txt", "content": "x"},
        ),
        (
            "workspace_file_edit",
            "app.workspace.edit.project_file_edit",
            {
                "project_id": "p",
                "relative_path": "f.txt",
                "old_string": "old",
                "new_string": "new",
            },
        ),
        (
            "workspace_apply_patch",
            "app.workspace.edit.project_apply_patch",
            {"project_id": "p", "relative_path": "f.txt", "patch": "--- a/f\n+++ b/f\n"},
        ),
    ],
)
def test_workspace_mutation_nonwriteable_project_requires_candidate_before_core(
    tool_name, patched_function, call_kwargs
):
    """Known non-writeable project roots must fail before filesystem mutation."""
    registry = MagicMock()
    registry.project_info.return_value = {"root": "/host/secret/read-only-project"}
    with patch(
        "examples.mcp_server.server._get_workspace_registry",
        return_value=registry,
    ), patch(
        "os.path.isdir",
        return_value=True,
    ), patch(
        "os.access",
        return_value=False,
    ), patch(
        patched_function,
        return_value={},
    ) as mutation:
        from examples.mcp_server import server as mcp_server_mod

        result = getattr(mcp_server_mod, f"gateway_{tool_name}")(**call_kwargs)

    assert result["ok"] is False
    assert result["error"]["code"] == "CANDIDATE_REQUIRED"
    assert result["error"]["retryable"] is False
    assert "writeable candidate clone" in result["error"]["hint"]
    assert "/host/secret/read-only-project" not in str(result)
    mutation.assert_not_called()


@requires_server
def test_workspace_mutation_writeable_project_preserves_write_path():
    """Per-project preflight must not block an ordinary writeable workspace."""
    registry = MagicMock()
    registry.project_info.return_value = {"root": "/workspace/writeable-project"}
    mock_result = {
        "project_id": "p",
        "path": "f.txt",
        "size": 1,
        "encoding": "utf-8",
    }
    with patch(
        "examples.mcp_server.server._get_workspace_registry",
        return_value=registry,
    ), patch(
        "os.path.isdir",
        return_value=True,
    ), patch(
        "os.access",
        return_value=True,
    ), patch(
        "app.workspace.edit.project_file_write",
        return_value=mock_result,
    ) as mutation:
        from examples.mcp_server.server import gateway_workspace_file_write

        result = gateway_workspace_file_write(
            project_id="p",
            relative_path="f.txt",
            content="x",
        )

    assert result["ok"] is True
    mutation.assert_called_once()


@requires_server
def test_workspace_mutation_unknown_project_preserves_core_error_taxonomy():
    """Preflight must not turn an unknown project into a candidate-routing error."""
    registry = MagicMock()
    registry.project_info.side_effect = ValueError("unknown project")
    with patch(
        "examples.mcp_server.server._get_workspace_registry",
        return_value=registry,
    ), patch(
        "app.workspace.edit.project_file_write",
        side_effect=ValueError("unknown project"),
    ) as mutation:
        from examples.mcp_server.server import gateway_workspace_file_write

        result = gateway_workspace_file_write(
            project_id="missing",
            relative_path="f.txt",
            content="x",
        )

    assert result["ok"] is False
    assert result["error"]["code"] == "TOOL_EXECUTION_FAILED"
    assert "unknown project" in result["error"]["message"]
    mutation.assert_called_once()


@requires_server
@pytest.mark.parametrize(
    ("tool_name", "patched_function", "call_kwargs"),
    [
        (
            "workspace_file_write",
            "app.workspace.edit.project_file_write",
            {"project_id": "p", "relative_path": "f.txt", "content": "x"},
        ),
        (
            "workspace_file_edit",
            "app.workspace.edit.project_file_edit",
            {
                "project_id": "p",
                "relative_path": "f.txt",
                "old_string": "old",
                "new_string": "new",
            },
        ),
        (
            "workspace_apply_patch",
            "app.workspace.edit.project_apply_patch",
            {"project_id": "p", "relative_path": "f.txt", "patch": "--- a/f\n+++ b/f\n"},
        ),
    ],
)
def test_workspace_mutation_erofs_maps_to_workspace_readonly(
    tool_name, patched_function, call_kwargs
):
    """A read-only project mount must be actionable, not TOOL_EXECUTION_FAILED."""
    with patch(
        "examples.mcp_server.server._get_workspace_registry"
    ) as mock_reg, patch(
        patched_function,
        side_effect=OSError(errno.EROFS, "Read-only file system"),
    ):
        mock_reg.return_value = MagicMock()
        from examples.mcp_server import server as mcp_server_mod

        result = getattr(mcp_server_mod, f"gateway_{tool_name}")(**call_kwargs)

    assert result["ok"] is False
    assert result["error"]["code"] == "WORKSPACE_READONLY"
    assert result["error"]["retryable"] is False
    assert "writeable candidate clone" in result["error"]["hint"]


@requires_server
def test_workspace_mutation_permission_error_maps_to_permission_denied():
    with patch(
        "examples.mcp_server.server._get_workspace_registry"
    ) as mock_reg, patch(
        "app.workspace.edit.project_file_edit",
        side_effect=PermissionError("permission denied"),
    ):
        mock_reg.return_value = MagicMock()
        from examples.mcp_server.server import gateway_workspace_file_edit

        result = gateway_workspace_file_edit(
            project_id="p",
            relative_path="f.txt",
            old_string="old",
            new_string="new",
        )

    assert result["ok"] is False
    assert result["error"]["code"] == "PERMISSION_DENIED"
