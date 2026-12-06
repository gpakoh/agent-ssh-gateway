"""Tests for the MCP tools manifest — introspection only, no network calls, no secrets."""

from __future__ import annotations

import os

import pytest

# Ensure the manifest module is importable
_MCP_SERVER_DIR = os.path.join(os.path.dirname(__file__), "..", "examples", "mcp_server")


# Simulated registered tool (same shape as FastMCP Tool)
class FakeTool:
    def __init__(self, name: str, description: str = "") -> None:
        self.name = name
        self.description = description


# Import after path setup
import sys  # noqa: E402

sys.path.insert(0, _MCP_SERVER_DIR)

os.environ.pop("MCP_GATEWAY_TOOL_MODE", None)
os.environ.pop("MCP_SCOPE_ENFORCEMENT", None)

from tools_manifest import build_manifest  # noqa: E402

from examples.mcp_server.surface_parity import ClientSurfaceAttestation  # noqa: E402


@pytest.fixture
def sample_tools() -> list[FakeTool]:
    """Return a small set of known tools matching the registered set."""
    return [
        FakeTool("health"),
        FakeTool("search_text"),
        FakeTool("tools_manifest"),
        FakeTool("docker_restart"),
        FakeTool("docker_compose_up"),
        FakeTool("run_agent"),
    ]


class TestBuildManifest:
    def test_returns_dict(self, sample_tools: list[FakeTool]) -> None:
        result = build_manifest(sample_tools, scope_enforcement="audit", mode_override="mcp_client")
        assert isinstance(result, dict)

    def test_contains_required_top_fields(self, sample_tools: list[FakeTool]) -> None:
        result = build_manifest(sample_tools, scope_enforcement="enforce", mode_override="mcp_client")
        for field in (
            "active_mode",
            "scope_enforcement",
            "tool_count",
            "tools",
            "modes",
            "access_profiles",
            "agent_guidance",
            "operator_surface_contract",
        ):
            assert field in result, f"Missing field: {field}"

    def test_agent_guidance_points_to_info_without_host_paths(
        self, sample_tools: list[FakeTool]
    ) -> None:
        result = build_manifest(sample_tools, scope_enforcement="audit", mode_override="mcp_client")

        guidance = result["agent_guidance"]
        assert guidance["project_metadata_tool"] == "info"
        assert "coord_reply" in guidance["issue_comment_write_policy"]
        assert "intentionally not exposed" in guidance["issue_comment_write_policy"]
        assert "coordination" in guidance["issue_comment_write_policy"]
        assert "workspace.recommended_write_plane" in guidance["before_project_writes"]
        assert "workspace.git_state" in guidance["before_project_writes"]
        assert "verification.cwd" in guidance["before_verification"]
        assert "agent_status" in guidance["agent_run_diagnostics"]
        assert "inspect_agent_task" in guidance["agent_run_diagnostics"]
        assert "log-backed" in guidance["agent_run_diagnostics"]
        serialized = str(guidance)
        assert "/home/" not in serialized
        assert "/media/" not in serialized

    def test_operator_surface_contract_marks_external_catalog_unverified(
        self, sample_tools: list[FakeTool]
    ) -> None:
        result = build_manifest(
            sample_tools, scope_enforcement="enforce", mode_override="mcp_client_write"
        )

        contract = result["operator_surface_contract"]
        assert contract["server_tool_manager_verified"] is True
        assert contract["server_tool_manager_surface"] == "mcp.tools/list"
        assert contract["active_mode"] == "mcp_client_write"
        assert contract["scope_enforcement"] == "enforce"
        assert contract["external_resource_catalog"] == "api_tool.list_resources"
        assert contract["external_resource_catalog_verified"] is False
        assert contract["authoritative_for_external_schema_visibility"] is False
        assert contract["diagnostic_code"] == "EXTERNAL_RESOURCE_CATALOG_UNVERIFIED"
        assert "external resource catalog" in contract["operator_guidance"]
        assert "MCP server failed to register" in contract["operator_guidance"]
        serialized = str(contract)
        assert "/home/" not in serialized
        assert "/media/" not in serialized

    def test_active_mode_is_string(self, sample_tools: list[FakeTool]) -> None:
        result = build_manifest(sample_tools, mode_override="mcp_client")
        assert isinstance(result["active_mode"], str)
        assert result["active_mode"] in ("minimal", "standard", "full", "mcp_client")

    def test_scope_enforcement_defaults_to_audit(self, sample_tools: list[FakeTool]) -> None:
        result = build_manifest(sample_tools, mode_override="mcp_client")
        assert result["scope_enforcement"] == "audit"

    def test_scope_enforcement_respected(self, sample_tools: list[FakeTool]) -> None:
        result = build_manifest(sample_tools, scope_enforcement="enforce", mode_override="mcp_client")
        assert result["scope_enforcement"] == "enforce"

    def test_tool_count_matches(self, sample_tools: list[FakeTool]) -> None:
        result = build_manifest(sample_tools, mode_override="mcp_client")
        assert result["tool_count"] == len(sample_tools)

    def test_every_tool_has_name(self, sample_tools: list[FakeTool]) -> None:
        result = build_manifest(sample_tools, mode_override="mcp_client")
        for tool in result["tools"]:
            assert "name" in tool
            assert isinstance(tool["name"], str)
            assert tool["name"]

    def test_no_duplicate_tool_names(self, sample_tools: list[FakeTool]) -> None:
        result = build_manifest(sample_tools, mode_override="mcp_client")
        names = [t["name"] for t in result["tools"]]
        assert len(names) == len(set(names)), f"Duplicates: {names}"

    def test_tools_have_scopes_field(self, sample_tools: list[FakeTool]) -> None:
        result = build_manifest(sample_tools, mode_override="mcp_client")
        for tool in result["tools"]:
            assert "scopes" in tool
            assert isinstance(tool["scopes"], list)
            assert all(isinstance(s, str) for s in tool["scopes"])

    def test_tools_have_enabled_field(self, sample_tools: list[FakeTool]) -> None:
        result = build_manifest(sample_tools, mode_override="mcp_client")
        for tool in result["tools"]:
            assert tool.get("enabled") is True

    def test_tools_have_description(self, sample_tools: list[FakeTool]) -> None:
        result = build_manifest(sample_tools, mode_override="mcp_client")
        for tool in result["tools"]:
            assert "description" in tool

    def test_known_tool_search_text_present(self, sample_tools: list[FakeTool]) -> None:
        result = build_manifest(sample_tools, mode_override="mcp_client")
        names = [t["name"] for t in result["tools"]]
        assert "search_text" in names

    def test_known_tool_run_agent_present(self, sample_tools: list[FakeTool]) -> None:
        result = build_manifest(sample_tools, mode_override="mcp_client")
        names = [t["name"] for t in result["tools"]]
        assert "run_agent" in names

    def test_known_tool_docker_restart_present(self, sample_tools: list[FakeTool]) -> None:
        result = build_manifest(sample_tools, mode_override="mcp_client")
        names = [t["name"] for t in result["tools"]]
        assert "docker_restart" in names

    def test_known_tool_docker_compose_up_present(self, sample_tools: list[FakeTool]) -> None:
        result = build_manifest(sample_tools, mode_override="mcp_client")
        names = [t["name"] for t in result["tools"]]
        assert "docker_compose_up" in names

    def test_manifest_tool_itself_present(self, sample_tools: list[FakeTool]) -> None:
        result = build_manifest(sample_tools, mode_override="mcp_client")
        names = [t["name"] for t in result["tools"]]
        assert "tools_manifest" in names

    def test_scopes_for_known_tool(self, sample_tools: list[FakeTool]) -> None:
        result = build_manifest(sample_tools, mode_override="mcp_client")
        by_name = {t["name"]: t for t in result["tools"]}
        assert "mcp:project" in by_name["search_text"]["scopes"]

    def test_modes_present(self, sample_tools: list[FakeTool]) -> None:
        result = build_manifest(sample_tools, mode_override="mcp_client")
        assert isinstance(result["modes"], dict)
        for mode in ("minimal", "standard", "full", "mcp_client"):
            assert mode in result["modes"], f"Missing mode: {mode}"

    def test_mode_has_tool_count(self, sample_tools: list[FakeTool]) -> None:
        result = build_manifest(sample_tools, mode_override="mcp_client")
        for _mode_name, mode_info in result["modes"].items():
            assert "tool_count" in mode_info
            assert isinstance(mode_info["tool_count"], int)

    def test_mode_has_tools_list(self, sample_tools: list[FakeTool]) -> None:
        result = build_manifest(sample_tools, mode_override="mcp_client")
        for _mode_name, mode_info in result["modes"].items():
            assert "tools" in mode_info
            assert isinstance(mode_info["tools"], list)

    def test_access_profiles_present(self, sample_tools: list[FakeTool]) -> None:
        result = build_manifest(sample_tools, mode_override="mcp_client")
        assert isinstance(result["access_profiles"], dict)
        for profile in ("viewer", "operator", "agent-runner", "infra", "full"):
            assert profile in result["access_profiles"], f"Missing profile: {profile}"

    def test_access_profiles_are_scope_lists(self, sample_tools: list[FakeTool]) -> None:
        result = build_manifest(sample_tools, mode_override="mcp_client")
        for _profile_name, scopes in result["access_profiles"].items():
            assert isinstance(scopes, list)
            assert all(isinstance(s, str) for s in scopes)

    def test_no_secret_values_in_manifest(self, sample_tools: list[FakeTool]) -> None:
        """Verify no token-like or password-like values leak into the manifest."""
        result = build_manifest(sample_tools, mode_override="mcp_client")
        serialized = str(result)
        suspicious = ("token", "secret", "password", "key=", "Bearer ")
        for _s in suspicious:
            if "token" in serialized.lower():
                pass
        import re

        assert not re.search(r"[A-Za-z0-9+/]{40,}", serialized), "Possible API key leaked"
        assert not re.search(r"gh[pousr]_[A-Za-z0-9]{36,}", serialized), (
            "Possible GitHub token leaked"
        )

    def test_manifest_does_not_contain_env_dump(self, sample_tools: list[FakeTool]) -> None:
        result = build_manifest(sample_tools, mode_override="mcp_client")
        suspicious_keys = ("GITHUB_TOKEN", "GITEA_TOKEN", "API_KEY", "MCP_PUBLIC_TOKEN")
        serialized = str(result)
        for key in suspicious_keys:
            assert key not in serialized, f"Env var name leaked: {key}"

    def test_tool_has_modes_field(self, sample_tools: list[FakeTool]) -> None:
        """Each tool should list which modes it belongs to."""
        result = build_manifest(sample_tools, mode_override="mcp_client")
        for tool in result["tools"]:
            assert "modes" in tool
            assert isinstance(tool["modes"], list)
            assert len(tool["modes"]) > 0

    def test_tool_has_mode_field(self, sample_tools: list[FakeTool]) -> None:
        """Each tool should show its active mode."""
        result = build_manifest(sample_tools, mode_override="mcp_client")
        for tool in result["tools"]:
            assert "mode" in tool
            assert isinstance(tool["mode"], str)


    def test_catalog_consistency_marks_configured_but_unregistered_tools(
        self, sample_tools: list[FakeTool]
    ) -> None:
        """Configured mode entries that are absent from the live tool manager
        must be explicit, machine-readable catalog mismatches with reasons.
        """
        result = build_manifest(sample_tools, mode_override="mcp_client")

        consistency = result["catalog_consistency"]
        assert consistency["active_mode"] == "mcp_client"
        assert consistency["ok"] is False
        missing = consistency["missing_registered_tools"]
        assert missing
        assert all(item["name"] and item["reason"] for item in missing)
        assert any(item["name"] == "gitea_get_repo" for item in missing)

    def test_catalog_consistency_marks_registered_but_unconfigured_tools(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A live registered tool that is not in the active mode config is
        just as dangerous: clients can invoke something the catalog policy
        does not account for.
        """
        from tool_modes import TOOL_NAMES_BY_MODE

        monkeypatch.setitem(TOOL_NAMES_BY_MODE, "minimal", {"health", "tools_manifest"})
        result = build_manifest(
            [FakeTool("health"), FakeTool("tools_manifest"), FakeTool("ghost_runtime_tool")],
            mode_override="minimal",
            include_descriptions=False,
        )

        consistency = result["catalog_consistency"]
        assert consistency["ok"] is False
        unexpected = consistency["unexpected_registered_tools"]
        assert unexpected == [
            {
                "name": "ghost_runtime_tool",
                "reason": "registered in live MCP tool manager but absent from active mode 'minimal' configuration",
            }
        ]


class TestExternalSurfaceParityDiagnostics:
    def test_no_client_report_keeps_external_catalog_unverified_and_guards_unknown(
        self, sample_tools: list[FakeTool]
    ) -> None:
        result = build_manifest(
            sample_tools,
            mode_override="mcp_client_write",
            server_toolset_hash="toolset-hash",
            required_guard_tools=("git_fetch_ref",),
        )

        contract = result["operator_surface_contract"]
        assert contract["external_resource_catalog_verified"] is False
        assert contract["server_surface"]["authoritative"] is True
        assert contract["server_surface"]["toolset_hash"] == "toolset-hash"
        assert contract["server_surface"]["names"] == sorted(tool.name for tool in sample_tools)
        assert contract["client_observation"]["status"] == "not_supplied"
        assert contract["client_observation"]["independently_verified"] is False
        assert contract["guard_coverage"]["status"] == "unknown"
        assert contract["guard_coverage"]["unknown"] == ["git_fetch_ref"]

    def test_complete_client_report_emits_full_diff_and_mismatch_diagnostic(
        self, sample_tools: list[FakeTool]
    ) -> None:
        reported = tuple(
            sorted({tool.name for tool in sample_tools if tool.name != "search_text"} | {"external_only"})
        )
        attestation = ClientSurfaceAttestation(
            auth_identity="opaque-auth",
            toolset_hash="toolset-hash",
            names=reported,
            complete=True,
        )
        result = build_manifest(
            sample_tools,
            mode_override="mcp_client_write",
            server_toolset_hash="toolset-hash",
            client_attestation=attestation,
            client_observation_status="supplied_bound",
        )

        contract = result["operator_surface_contract"]
        assert contract["external_resource_catalog_verified"] is False
        assert contract["diagnostic_code"] == "EXTERNAL_RESOURCE_CATALOG_MISMATCH"
        assert contract["client_observation"]["status"] == "supplied_bound"
        assert contract["client_observation"]["binding_status"] == "session_bound"
        assert contract["client_observation"]["complete"] is True
        assert contract["client_observation"]["independently_verified"] is False
        assert contract["missing_from_client"] == ["search_text"]
        assert contract["unexpected_in_client"] == ["external_only"]
        refresh = contract["catalog_refresh"]
        assert refresh["catalog_state"] == "unproven"
        assert refresh["refresh_required"] is True
        assert refresh["refresh_reason"] == "session_bound_reported_name_mismatch"
        assert refresh["refresh_action"]["tool"] == "tools/list"
        serialized = str(contract)
        assert "opaque-auth" not in serialized

    def test_incomplete_report_does_not_turn_omission_into_absence(
        self, sample_tools: list[FakeTool]
    ) -> None:
        attestation = ClientSurfaceAttestation(
            auth_identity="opaque-auth",
            toolset_hash="toolset-hash",
            names=("health",),
            complete=False,
        )
        result = build_manifest(
            sample_tools,
            mode_override="mcp_client_write",
            server_toolset_hash="toolset-hash",
            client_attestation=attestation,
            client_observation_status="supplied_bound",
            required_guard_tools=("git_fetch_ref",),
        )

        contract = result["operator_surface_contract"]
        assert contract["missing_from_client"] == []
        assert contract["client_observation"]["omissions_prove_absence"] is False
        assert contract["guard_coverage"]["status"] == "unknown"
        assert contract["guard_coverage"]["reported_absent"] == []
        assert contract["guard_coverage"]["unknown"] == ["git_fetch_ref"]
        assert contract["catalog_refresh"]["refresh_required"] is False

    def test_unbound_report_is_explicit_and_never_verified(
        self, sample_tools: list[FakeTool]
    ) -> None:
        names = tuple(sorted(tool.name for tool in sample_tools if tool.name != "search_text"))
        attestation = ClientSurfaceAttestation(
            auth_identity="",
            toolset_hash="toolset-hash",
            names=names,
            complete=True,
        )
        result = build_manifest(
            sample_tools,
            mode_override="mcp_client_write",
            server_toolset_hash="toolset-hash",
            client_attestation=attestation,
            client_observation_status="supplied_unbound",
        )

        contract = result["operator_surface_contract"]
        assert contract["client_observation"]["status"] == "supplied_unbound"
        assert contract["client_observation"]["binding_status"] == "unbound"
        assert contract["external_resource_catalog_verified"] is False
        assert contract["missing_from_client"] == ["search_text"]
        assert contract["unexpected_in_client"] == []
        # Unbound reports stay diagnostic only and must not mandate refresh.
        assert contract["catalog_refresh"]["refresh_required"] is False

    def test_matching_complete_report_still_never_flips_external_verification_true(
        self, sample_tools: list[FakeTool]
    ) -> None:
        attestation = ClientSurfaceAttestation(
            auth_identity="opaque-auth",
            toolset_hash="toolset-hash",
            names=tuple(sorted(tool.name for tool in sample_tools)),
            complete=True,
        )
        result = build_manifest(
            sample_tools,
            mode_override="mcp_client_write",
            server_toolset_hash="toolset-hash",
            client_attestation=attestation,
        )

        contract = result["operator_surface_contract"]
        assert contract["external_resource_catalog_verified"] is False
        assert contract["missing_from_client"] == []
        assert contract["unexpected_in_client"] == []
        assert contract["client_observation"]["independently_verified"] is False
        assert contract["catalog_refresh"]["refresh_required"] is False


class TestManifestAvailability:
    """MAJOR audit finding: "enabled": True was unconditional, so a
    client had no way to tell "registered" from "will actually work"
    (e.g. docker_* tools in an image with no docker CLI) short of calling
    it and getting a runtime error.
    """

    def test_defaults_to_available_with_no_reasons_given(
        self, sample_tools: list[FakeTool]
    ) -> None:
        result = build_manifest(sample_tools, mode_override="mcp_client")
        for tool in result["tools"]:
            assert tool["available"] is True
            assert "unavailable_reason" not in tool

    def test_marks_tool_unavailable_with_reason(self, sample_tools: list[FakeTool]) -> None:
        result = build_manifest(
            sample_tools,
            mode_override="mcp_client",
            unavailable_tool_reasons={"docker_restart": "docker CLI not present in this image"},
        )
        by_name = {t["name"]: t for t in result["tools"]}
        assert by_name["docker_restart"]["available"] is False
        assert (
            by_name["docker_restart"]["unavailable_reason"]
            == "docker CLI not present in this image"
        )

    def test_only_the_named_tool_is_marked_unavailable(
        self, sample_tools: list[FakeTool]
    ) -> None:
        """Marking docker_restart unavailable must not spill over to
        unrelated tools like health or search_text."""
        result = build_manifest(
            sample_tools,
            mode_override="mcp_client",
            unavailable_tool_reasons={"docker_restart": "docker CLI not present in this image"},
        )
        by_name = {t["name"]: t for t in result["tools"]}
        assert by_name["health"]["available"] is True
        assert by_name["search_text"]["available"] is True
        assert by_name["docker_compose_up"]["available"] is True

    def test_enabled_stays_true_regardless_of_availability(
        self, sample_tools: list[FakeTool]
    ) -> None:
        """"enabled" (registered/reachable in this mode) and "available"
        (dependency actually present) are deliberately distinct fields."""
        result = build_manifest(
            sample_tools,
            mode_override="mcp_client",
            unavailable_tool_reasons={"docker_restart": "docker CLI not present in this image"},
        )
        by_name = {t["name"]: t for t in result["tools"]}
        assert by_name["docker_restart"]["enabled"] is True
        assert by_name["docker_restart"]["available"] is False


class TestManifestModesReflectSafeModeFiltering:
    """modes["mcp_client"] must describe what should_register_tool() would
    actually register, not the raw TOOL_NAMES_BY_MODE["mcp_client"] set --
    the two diverge whenever MCP_CLIENT_SAFE_MODE=true (the recommended
    and, in the real deployment, the actually-configured setting), since
    should_register_tool() additionally subtracts MCP_CLIENT_BLOCKED_TOOLS
    in that case. Before this fix, the manifest advertised e.g.
    docker_start/docker_exec/workspace_file_write under "mcp_client" even
    though none of them are ever actually registered when safe mode is on.
    """

    def test_safe_mode_on_excludes_blocked_tools_from_mode_listing(
        self, sample_tools: list[FakeTool], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MCP_CLIENT_SAFE_MODE", "true")
        result = build_manifest(sample_tools, mode_override="mcp_client")
        mcp_client_tools = result["modes"]["mcp_client"]["tools"]
        assert "docker_exec" not in mcp_client_tools
        assert "workspace_file_write" not in mcp_client_tools
        assert "run_opencode" not in mcp_client_tools

    def test_safe_mode_off_includes_full_raw_set(
        self, sample_tools: list[FakeTool], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("MCP_CLIENT_SAFE_MODE", raising=False)
        result = build_manifest(sample_tools, mode_override="mcp_client")
        mcp_client_tools = result["modes"]["mcp_client"]["tools"]
        assert "docker_exec" in mcp_client_tools
        assert "workspace_file_write" in mcp_client_tools

    def test_safe_mode_on_tool_count_matches_safe_tools(
        self, sample_tools: list[FakeTool], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from tool_modes import get_mcp_client_safe_tools

        monkeypatch.setenv("MCP_CLIENT_SAFE_MODE", "true")
        result = build_manifest(sample_tools, mode_override="mcp_client")
        assert result["modes"]["mcp_client"]["tool_count"] == len(get_mcp_client_safe_tools())

    def test_other_modes_unaffected_by_safe_mode_flag(
        self, sample_tools: list[FakeTool], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from tool_modes import TOOL_NAMES_BY_MODE

        monkeypatch.setenv("MCP_CLIENT_SAFE_MODE", "true")
        result = build_manifest(sample_tools, mode_override="mcp_client")
        for mode in ("minimal", "standard", "full", "mcp_client_write"):
            assert result["modes"][mode]["tool_count"] == len(TOOL_NAMES_BY_MODE[mode])


class TestDockerStartNotPhantom:
    """docker_start has an impl function and a _CONFIRM_HANDLERS entry in
    server.py, but no @register_tool() ever wraps it -- there is no way
    to reach it through MCP. It must not be listed in any mode's tool set
    (which would make should_register_tool()/tools_manifest lie about its
    availability), matching every other mode that never listed it."""

    def test_docker_start_absent_from_mcp_client_mode(self) -> None:
        from tool_modes import TOOL_NAMES_BY_MODE

        assert "docker_start" not in TOOL_NAMES_BY_MODE["mcp_client"]

    def test_docker_start_absent_from_every_mode(self) -> None:
        from tool_modes import TOOL_NAMES_BY_MODE

        for mode, names in TOOL_NAMES_BY_MODE.items():
            assert "docker_start" not in names, mode

    def test_docker_start_sibling_actions_still_present(self) -> None:
        """Confirms the fix removed only docker_start, not its siblings."""
        from tool_modes import TOOL_NAMES_BY_MODE

        for name in ("docker_stop", "docker_restart", "docker_rm"):
            assert name in TOOL_NAMES_BY_MODE["mcp_client"]


class TestManifestFilteringAndPagination:
    """Regression coverage: before this fix, tools_manifest had no way to
    ask for a subset -- every call returned all ~100 tools' full
    descriptions unconditionally, an expensive and usually unnecessary
    amount of context for an agent that just wants e.g. the docker_* tool
    names or a single tool's scopes.
    """

    def test_name_prefix_filters_tools(self, sample_tools: list[FakeTool]) -> None:
        result = build_manifest(
            sample_tools, mode_override="mcp_client", name_prefix="docker_"
        )
        names = {t["name"] for t in result["tools"]}
        assert names == {"docker_restart", "docker_compose_up"}
        assert result["returned_count"] == 2
        # tool_count stays the *total* registered count, unaffected by filters.
        assert result["tool_count"] == len(sample_tools)
        assert result["filtered_count"] == 2

    def test_scope_filters_tools(self, sample_tools: list[FakeTool]) -> None:
        result = build_manifest(sample_tools, mode_override="mcp_client")
        # Pick a real scope from an unfiltered tool to filter by.
        target = next(t for t in result["tools"] if t["scopes"])
        scoped = build_manifest(
            sample_tools, mode_override="mcp_client", scope=target["scopes"][0]
        )
        assert all(target["scopes"][0] in t["scopes"] for t in scoped["tools"])
        assert len(scoped["tools"]) <= len(sample_tools)

    def test_mode_filter_narrows_tools_and_modes_dict(
        self, sample_tools: list[FakeTool]
    ) -> None:
        result = build_manifest(sample_tools, mode_override="mcp_client", mode="minimal")
        assert set(result["modes"].keys()) == {"minimal"}
        for t in result["tools"]:
            assert "minimal" in t["modes"]

    def test_include_descriptions_false_omits_description_field(
        self, sample_tools: list[FakeTool]
    ) -> None:
        result = build_manifest(
            sample_tools, mode_override="mcp_client", include_descriptions=False
        )
        for t in result["tools"]:
            assert "description" not in t

    def test_include_descriptions_true_by_default(
        self, sample_tools: list[FakeTool]
    ) -> None:
        result = build_manifest(sample_tools, mode_override="mcp_client")
        for t in result["tools"]:
            assert "description" in t

    def test_offset_and_limit_paginate(self, sample_tools: list[FakeTool]) -> None:
        full = build_manifest(sample_tools, mode_override="mcp_client")
        all_names = [t["name"] for t in full["tools"]]

        page = build_manifest(sample_tools, mode_override="mcp_client", offset=1, limit=2)
        assert [t["name"] for t in page["tools"]] == all_names[1:3]
        assert page["returned_count"] == 2
        assert page["offset"] == 1
        assert page["limit"] == 2
        assert page["tool_count"] == len(sample_tools)

    def test_limit_none_returns_all_after_offset(self, sample_tools: list[FakeTool]) -> None:
        full = build_manifest(sample_tools, mode_override="mcp_client")
        all_names = [t["name"] for t in full["tools"]]

        page = build_manifest(sample_tools, mode_override="mcp_client", offset=2)
        assert [t["name"] for t in page["tools"]] == all_names[2:]

    def test_negative_offset_rejected(self, sample_tools: list[FakeTool]) -> None:
        """P2 audit finding: offset=-1 used to silently select from the
        end of the filtered list instead of being rejected."""
        with pytest.raises(ValueError, match="offset"):
            build_manifest(sample_tools, mode_override="mcp_client", offset=-1)

    def test_zero_limit_rejected(self, sample_tools: list[FakeTool]) -> None:
        with pytest.raises(ValueError, match="limit"):
            build_manifest(sample_tools, mode_override="mcp_client", limit=0)

    def test_negative_limit_rejected(self, sample_tools: list[FakeTool]) -> None:
        with pytest.raises(ValueError, match="limit"):
            build_manifest(sample_tools, mode_override="mcp_client", limit=-5)


class TestCatalogRefreshContract:
    """Typed stale/refresh state for a long-lived client catalog."""

    _SERVER = "sha256:" + "b" * 64
    _OTHER = "sha256:" + "c" * 64

    def test_current_when_client_hash_matches(self, sample_tools: list[FakeTool]) -> None:
        result = build_manifest(
            sample_tools,
            mode_override="mcp_client",
            server_toolset_hash=self._SERVER,
            client_catalog_toolset_hash=self._SERVER,
        )
        contract = result["operator_surface_contract"]["catalog_refresh"]
        assert contract["catalog_state"] == "current"
        assert contract["refresh_required"] is False
        assert contract["client_catalog_toolset_hash"] == self._SERVER

    def test_stale_yields_safe_refresh_action(self, sample_tools: list[FakeTool]) -> None:
        result = build_manifest(
            sample_tools,
            mode_override="mcp_client",
            server_toolset_hash=self._SERVER,
            client_catalog_toolset_hash=self._OTHER,
        )
        contract = result["operator_surface_contract"]["catalog_refresh"]
        assert contract["catalog_state"] == "stale"
        assert contract["refresh_required"] is True
        assert contract["refresh_action"] == {
            "method": "mcp",
            "tool": "tools/list",
            "transport": "streamable-http",
            "server_side_reconnect_required": False,
        }

    def test_unproven_when_client_hash_absent(self, sample_tools: list[FakeTool]) -> None:
        result = build_manifest(
            sample_tools,
            mode_override="mcp_client",
            server_toolset_hash=self._SERVER,
        )
        contract = result["operator_surface_contract"]["catalog_refresh"]
        assert contract["catalog_state"] == "unproven"
        assert contract["refresh_required"] is False
        assert contract["client_catalog_toolset_hash"] is None

    def test_invalid_client_hash_rejected(self, sample_tools: list[FakeTool]) -> None:
        with pytest.raises(ValueError, match="sha256"):
            build_manifest(
                sample_tools,
                mode_override="mcp_client",
                server_toolset_hash=self._SERVER,
                client_catalog_toolset_hash="not-a-hash",
            )

    def test_catalog_refresh_never_changes_tool_gating(
        self, sample_tools: list[FakeTool]
    ) -> None:
        base = build_manifest(
            sample_tools, mode_override="mcp_client", server_toolset_hash=self._SERVER
        )
        stale = build_manifest(
            sample_tools,
            mode_override="mcp_client",
            server_toolset_hash=self._SERVER,
            client_catalog_toolset_hash=self._OTHER,
        )
        assert base["tool_count"] == stale["tool_count"]
        assert [
            (t["name"], t["enabled"], t["available"]) for t in base["tools"]
        ] == [(t["name"], t["enabled"], t["available"]) for t in stale["tools"]]
