"""Tests for MCP handoff mode and write permission."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

EXAMPLE_DIR = Path(__file__).resolve().parents[1] / "examples" / "mcp_server"


def _import(monkeypatch: pytest.MonkeyPatch, name: str):
    monkeypatch.syspath_prepend(str(EXAMPLE_DIR))
    sys.modules.pop(name, None)
    return importlib.import_module(name)


class TestWriteModes:
    def test_defaults_to_off(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.delenv("MCP_GATEWAY_WRITE_MODE", raising=False)
        wm = _import(monkeypatch, "write_modes")
        assert wm.get_write_mode() == "off"

    def test_handoff_write_blocked_in_off(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("MCP_GATEWAY_WRITE_MODE", "off")
        wm = _import(monkeypatch, "write_modes")
        with pytest.raises(wm.WritePermissionError):
            wm.assert_handoff_write_allowed()

    def test_handoff_write_allowed_in_handoff(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("MCP_GATEWAY_WRITE_MODE", "handoff")
        wm = _import(monkeypatch, "write_modes")
        wm.assert_handoff_write_allowed()

    def test_handoff_write_allowed_in_full(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("MCP_GATEWAY_WRITE_MODE", "full")
        wm = _import(monkeypatch, "write_modes")
        wm.assert_handoff_write_allowed()

    def test_invalid_mode_raises(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("MCP_GATEWAY_WRITE_MODE", "bogus")
        wm = _import(monkeypatch, "write_modes")
        with pytest.raises(wm.WriteModeError):
            wm.get_write_mode()


class TestBuildHandoffPlan:
    def test_contains_task(self, monkeypatch: pytest.MonkeyPatch):
        handoff = _import(monkeypatch, "handoff")
        plan = handoff.build_handoff_plan("Fix failing tests", agent="opencode")
        assert "Fix failing tests" in plan

    def test_contains_contract(self, monkeypatch: pytest.MonkeyPatch):
        handoff = _import(monkeypatch, "handoff")
        plan = handoff.build_handoff_plan("fix", agent="opencode")
        assert ".ai-bridge/agent-status.md" in plan
        assert ".ai-bridge/implementation-diff.patch" in plan
        assert "Do not expose secrets" in plan

    def test_contains_notes_when_provided(self, monkeypatch: pytest.MonkeyPatch):
        handoff = _import(monkeypatch, "handoff")
        plan = handoff.build_handoff_plan("fix", notes="Use Python 3.12")
        assert "Use Python 3.12" in plan

    def test_no_notes_when_omitted(self, monkeypatch: pytest.MonkeyPatch):
        handoff = _import(monkeypatch, "handoff")
        plan = handoff.build_handoff_plan("fix")
        assert "## Additional notes" not in plan


class TestWriteHandoffPlan:
    def test_writes_only_current_plan(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("MCP_GATEWAY_WRITE_MODE", "handoff")
        handoff = _import(monkeypatch, "handoff")

        class FakeClient:
            def __init__(self):
                self.calls = []

            def write_file(self, path, content, session_id=None, mode="overwrite"):
                self.calls.append((path, content, session_id, mode))
                return {"path": path, "mode": mode}

        client = FakeClient()
        result = handoff.write_handoff_plan(client, task="Do work", session_id="s1")
        assert result["path"] == ".ai-bridge/current-plan.md"
        assert client.calls[0][0] == ".ai-bridge/current-plan.md"
        assert client.calls[0][2] == "s1"
        assert client.calls[0][3] == "overwrite"

    def test_blocked_when_write_mode_off(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("MCP_GATEWAY_WRITE_MODE", "off")
        handoff = _import(monkeypatch, "handoff")

        with pytest.raises(PermissionError):
            handoff.write_handoff_plan(None, task="x")  # type: ignore[arg-type]


class TestHandoffToolVisibility:
    def test_full_includes_handoff_tools(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("MCP_GATEWAY_TOOL_MODE", "full")
        tm = _import(monkeypatch, "tool_modes")

        assert tm.should_register_tool("write_handoff_plan") is True
        assert tm.should_register_tool("read_handoff") is True
        assert tm.should_register_tool("show_handoff_status") is True

    def test_standard_excludes_handoff_tools(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("MCP_GATEWAY_TOOL_MODE", "standard")
        tm = _import(monkeypatch, "tool_modes")

        assert tm.should_register_tool("write_handoff_plan") is False


class TestReadHandoff:
    def test_returns_paths(self, monkeypatch: pytest.MonkeyPatch):
        handoff = _import(monkeypatch, "handoff")

        class FakeClient:
            api_key = "k"
            session_id = "s"

            def read_file(self, path, session_id=None):
                return {"content": "# plan", "path": path}

        result = handoff.read_handoff(FakeClient(), session_id="s")  # type: ignore[arg-type]
        assert "current_plan" in result["files"]
        assert result["paths"]["current_plan"] == ".ai-bridge/current-plan.md"
        assert result["paths"]["agent_status"] == ".ai-bridge/agent-status.md"

    def test_errors_on_read_failure(self, monkeypatch: pytest.MonkeyPatch):
        handoff = _import(monkeypatch, "handoff")

        class FailingClient:
            api_key = "k"
            session_id = "s"

            def read_file(self, path, session_id=None):
                raise RuntimeError("not found")

        result = handoff.read_handoff(FailingClient(), session_id="s")  # type: ignore[arg-type]
        assert "current_plan" in result["errors"]
        assert result["files"] == {}


class TestProjectHandoffStatus:
    """The status read must not turn unavailable metadata into absent work."""

    @staticmethod
    def _tools(monkeypatch, root):
        # Preserve module identity: other collected tests import functions
        # from this module and patch its globals by module name.
        monkeypatch.syspath_prepend(str(EXAMPLE_DIR))
        tools = importlib.import_module("mcp_client_tools")
        monkeypatch.setattr(tools, "_resolve_project", lambda _project: root)
        # The old ls path would fail with permission denied, then claim absence.
        monkeypatch.setattr(tools, "run_project_command", lambda *_args: {
            "outcome": "failed", "exit_code": 2, "stderr": "Permission denied",
        })
        return tools

    def test_missing_directory_is_distinct_from_missing_root(self, tmp_path, monkeypatch):
        tools = self._tools(monkeypatch, tmp_path)
        result = tools.show_handoff_status(None, "example")
        assert result["exit_code"] == 0
        assert result["stdout"] == "(no .ai-bridge directory)"
        assert result["handoff_status"]["state"] == "absent"
        assert result["handoff_status"]["authorizes_mutation"] is False
        assert result["handoff_status"]["legacy_inventory"]["state"] == "absent"

        monkeypatch.setattr(tools, "_resolve_project", lambda _project: tmp_path / "gone")
        result = tools.show_handoff_status(None, "example")
        assert result["exit_code"] != 0
        assert result["handoff_status"]["state"] == "unavailable"
        assert result["handoff_status"]["legacy_inventory"]["state"] == "unavailable"
        assert "no .ai-bridge" not in result["stdout"]

    def test_fixed_metadata_only_and_freshness_unbound(self, tmp_path, monkeypatch):
        tools = self._tools(monkeypatch, tmp_path)
        bridge = tmp_path / ".ai-bridge"
        bridge.mkdir()
        (bridge / "current-plan.md").write_text("PRIVATE_PLAN_BODY")
        (bridge / "other-private-file").write_text("PRIVATE_UNRELATED")
        result = tools.show_handoff_status(None, "example")
        status = result["handoff_status"]
        assert result["exit_code"] == 0
        assert status["state"] == "observed"
        assert status["observation_plane"] == "registered_host_workspace"
        assert status["freshness"] == "unbound"
        assert status["atomic_snapshot"] is False
        assert status["files"]["current_plan"]["state"] == "present"
        assert status["files"]["current_plan"]["size_bytes"] == len("PRIVATE_PLAN_BODY")
        assert status["files"]["agent_status"]["state"] == "absent"
        assert status["files"]["implementation_diff"]["state"] == "absent"
        assert "PRIVATE" not in str(result)
        assert "other-private-file" not in str(result)
        assert str(tmp_path) not in str(result)

    @pytest.mark.parametrize("with_status", [False, True])
    def test_legacy_inventory_reports_exact_bounded_bytes(self, tmp_path, monkeypatch, with_status):
        import hashlib

        tools = self._tools(monkeypatch, tmp_path)
        bridge = tmp_path / ".ai-bridge"
        bridge.mkdir()
        (bridge / "tasks").mkdir()
        (bridge / "archive").mkdir()
        raw = b"PRIVATE_PLAN\x00\xff"
        (bridge / "current-plan.md").write_bytes(raw)
        expected = [{
            "path": ".ai-bridge/current-plan.md",
            "size_bytes": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
        }]
        if with_status:
            status_raw = b"PRIVATE_STATUS"
            (bridge / "agent-status.md").write_bytes(status_raw)
            expected.append({
                "path": ".ai-bridge/agent-status.md",
                "size_bytes": len(status_raw),
                "sha256": hashlib.sha256(status_raw).hexdigest(),
            })
        result = tools.show_handoff_status(None, "example")
        inventory = result["handoff_status"]["legacy_inventory"]
        assert inventory["state"] == "observed"
        assert inventory["files"] == expected
        assert inventory["atomic_snapshot"] is False
        assert inventory["authorizes_mutation"] is False
        assert "PRIVATE" not in str(result)
        assert str(tmp_path) not in str(result)
        assert (bridge / "current-plan.md").read_bytes() == raw

    @pytest.mark.parametrize("fault", [
        "unknown", "task", "archive", "symlink", "hardlink", "oversize", "combined", "fifo",
    ])
    def test_legacy_inventory_fails_closed_without_partial_fingerprints(
        self, tmp_path, monkeypatch, fault,
    ):
        import os

        tools = self._tools(monkeypatch, tmp_path)
        bridge = tmp_path / ".ai-bridge"
        bridge.mkdir()
        plan = bridge / "current-plan.md"
        plan.write_bytes(b"PRIVATE_PLAN")
        status = bridge / "agent-status.md"
        if fault == "unknown":
            (bridge / "PRIVATE_OTHER").write_bytes(b"secret")
        elif fault in {"task", "archive"}:
            (bridge / ("tasks" if fault == "task" else "archive") / "PRIVATE_TASK").mkdir(parents=True)
        elif fault == "symlink":
            status.symlink_to(plan)
        elif fault == "hardlink":
            status.hardlink_to(plan)
        elif fault == "oversize":
            status.write_bytes(b"x" * (256 * 1024 + 1))
        elif fault == "combined":
            status.write_bytes(b"x" * (256 * 1024))
        else:
            os.mkfifo(status)
        result = tools.show_handoff_status(None, "example")
        inventory = result["handoff_status"]["legacy_inventory"]
        assert inventory["state"] == "blocked"
        assert inventory["files"] == []
        assert inventory["authorizes_mutation"] is False
        assert "PRIVATE" not in str(result)
        assert plan.read_bytes() == b"PRIVATE_PLAN"

    @pytest.mark.parametrize("fault", ["replace_plan", "new_status", "replace_bridge"])
    def test_legacy_inventory_refuses_changed_layout(self, tmp_path, monkeypatch, fault):
        tools = self._tools(monkeypatch, tmp_path)
        bridge = tmp_path / ".ai-bridge"
        bridge.mkdir()
        plan = bridge / "current-plan.md"
        plan.write_bytes(b"PRIVATE_PLAN")
        original_read = tools.os.read
        changed = False

        def change_after_read(fd, count):
            nonlocal changed
            chunk = original_read(fd, count)
            if chunk == b"PRIVATE_PLAN" and not changed:
                changed = True
                if fault == "replace_plan":
                    plan.unlink()
                    plan.write_bytes(b"PRIVATE_REPLACEMENT")
                elif fault == "new_status":
                    (bridge / "agent-status.md").write_bytes(b"PRIVATE_STATUS")
                else:
                    bridge.rename(tmp_path / "old-bridge")
                    bridge.mkdir()
            return chunk

        monkeypatch.setattr(tools.os, "read", change_after_read)
        result = tools.show_handoff_status(None, "example")
        inventory = result["handoff_status"]["legacy_inventory"]
        assert changed
        assert inventory["state"] == "blocked"
        assert inventory["files"] == []
        assert "PRIVATE" not in str(result)

    def test_symlink_directory_and_file_are_not_followed(self, tmp_path, monkeypatch):
        tools = self._tools(monkeypatch, tmp_path)
        external = tmp_path / "external"
        external.mkdir()
        (external / "current-plan.md").write_text("PRIVATE_PLAN_BODY")
        bridge = tmp_path / ".ai-bridge"
        bridge.symlink_to(external, target_is_directory=True)
        result = tools.show_handoff_status(None, "example")
        assert result["exit_code"] != 0
        assert result["handoff_status"]["state"] == "unavailable"
        bridge.unlink()
        bridge.mkdir()
        (bridge / "current-plan.md").symlink_to(external / "current-plan.md")
        result = tools.show_handoff_status(None, "example")
        status = result["handoff_status"]
        assert status["state"] == "partial"
        assert status["files"]["current_plan"] == {"state": "unsafe"}
        assert status["freshness"] == "unknown"
        assert "PRIVATE_PLAN_BODY" not in str(result)

    @pytest.mark.parametrize("failure", [PermissionError, TimeoutError])
    def test_failed_directory_probe_is_not_absence(self, tmp_path, monkeypatch, failure):
        tools = self._tools(monkeypatch, tmp_path)
        original_open = tools.os.open

        def fail_bridge(path, *args, **kwargs):
            if path == ".ai-bridge":
                raise failure("PRIVATE_FAILURE_DETAILS")
            return original_open(path, *args, **kwargs)

        monkeypatch.setattr(tools.os, "open", fail_bridge)
        result = tools.show_handoff_status(None, "example")
        assert result["exit_code"] != 0
        assert result["handoff_status"]["state"] == "unavailable"
        assert "PRIVATE_FAILURE_DETAILS" not in str(result)
        assert "no .ai-bridge" not in result["stdout"]


class TestProjectHandoffRead:
    @staticmethod
    def _tools(monkeypatch, root):
        monkeypatch.syspath_prepend(str(EXAMPLE_DIR))
        tools = importlib.import_module("mcp_client_tools")
        monkeypatch.setattr(tools, "_resolve_project", lambda _project: root)
        monkeypatch.setattr(tools, "run_project_command", lambda *_args: {
            "outcome": "passed", "exit_code": 0, "stdout": "LEGACY_CAT", "stderr": "",
        })
        return tools

    def test_absence_and_exact_utf8_evidence(self, tmp_path, monkeypatch):
        import hashlib

        tools = self._tools(monkeypatch, tmp_path)
        result = tools.read_handoff(None, "example")
        assert result["stdout"] == "(no handoff plan)"
        assert result["handoff_read"]["state"] == "absent"
        bridge = tmp_path / ".ai-bridge"
        bridge.mkdir()
        raw = "Plan: π\n".encode()
        (bridge / "current-plan.md").write_bytes(raw)
        result = tools.read_handoff(None, "example")
        assert result["stdout"] == raw.decode()
        evidence = result["handoff_read"]
        assert evidence["state"] == "observed"
        assert evidence["raw_sha256"] == hashlib.sha256(raw).hexdigest()
        assert evidence["size_bytes"] == len(raw)
        assert evidence["freshness"] == "unbound"
        assert evidence["authorizes_mutation"] is False
        assert evidence["atomic_snapshot"] is False

    @pytest.mark.parametrize("kind", ["symlink", "hardlink", "directory", "fifo",
                                      "oversize", "invalid_utf8", "symlink_parent"])
    def test_unsafe_plan_has_no_contents(self, tmp_path, monkeypatch, kind):
        import os

        tools = self._tools(monkeypatch, tmp_path)
        bridge = tmp_path / ".ai-bridge"
        outside = tmp_path / "outside"
        outside.mkdir()
        secret = outside / "current-plan.md"
        secret.write_text("PRIVATE_PLAN")
        if kind == "symlink_parent":
            bridge.symlink_to(outside, target_is_directory=True)
        else:
            bridge.mkdir()
            plan = bridge / "current-plan.md"
            if kind == "symlink":
                plan.symlink_to(secret)
            elif kind == "hardlink":
                plan.hardlink_to(secret)
            elif kind == "directory":
                plan.mkdir()
            elif kind == "fifo":
                os.mkfifo(plan)
            elif kind == "oversize":
                plan.write_bytes(b"PRIVATE_PLAN" * 65536)
            else:
                plan.write_bytes(b"PRIVATE_PLAN\xff")
        result = tools.read_handoff(None, "example")
        assert result["exit_code"] != 0
        assert result["handoff_read"]["state"] != "absent"
        assert "PRIVATE_PLAN" not in str(result)
        assert str(tmp_path) not in str(result)

    def test_permission_error_is_not_missing(self, tmp_path, monkeypatch):
        tools = self._tools(monkeypatch, tmp_path)
        original_open = tools.os.open

        def fail_bridge(path, *args, **kwargs):
            if path == ".ai-bridge":
                raise PermissionError("PRIVATE_DETAILS")
            return original_open(path, *args, **kwargs)

        monkeypatch.setattr(tools.os, "open", fail_bridge)
        result = tools.read_handoff(None, "example")
        assert result["exit_code"] != 0
        assert result["handoff_read"]["state"] == "unavailable"
        assert "PRIVATE_DETAILS" not in str(result)


    def test_byte_limit_and_redacted_root(self, tmp_path, monkeypatch):
        import hashlib

        tools = self._tools(monkeypatch, tmp_path)
        bridge = tmp_path / ".ai-bridge"
        bridge.mkdir()
        plan = bridge / "current-plan.md"
        raw = str(tmp_path).encode() + b"/note\n"
        raw += b"x" * (65536 - len(raw))
        plan.write_bytes(raw)
        result = tools.read_handoff(None, "example")
        assert result["handoff_read"]["state"] == "observed"
        assert result["handoff_read"]["size_bytes"] == 65536
        assert result["handoff_read"]["raw_sha256"] == hashlib.sha256(raw).hexdigest()
        assert result["stdout"].startswith("./note\n")
        assert str(tmp_path) not in str(result)
        plan.write_bytes(raw + b"x")
        result = tools.read_handoff(None, "example")
        assert result["handoff_read"]["state"] == "oversize"
        assert result["stdout"] == ""

    def test_replaced_plan_during_read_is_not_returned(self, tmp_path, monkeypatch):
        tools = self._tools(monkeypatch, tmp_path)
        bridge = tmp_path / ".ai-bridge"
        bridge.mkdir()
        plan = bridge / "current-plan.md"
        plan.write_bytes(b"ORIGINAL_PRIVATE")
        replacement = bridge / "replacement"
        replacement.write_bytes(b"REPLACED_PRIVATE")
        original_read = tools.os.read

        def replace_after_read(fd, count):
            chunk = original_read(fd, count)
            if chunk == b"ORIGINAL_PRIVATE":
                replacement.replace(plan)
            return chunk

        monkeypatch.setattr(tools.os, "read", replace_after_read)
        result = tools.read_handoff(None, "example")
        assert result["handoff_read"]["state"] == "unstable"
        assert result["exit_code"] != 0
        assert "PRIVATE" not in str(result)
        assert "raw_sha256" not in result["handoff_read"]
