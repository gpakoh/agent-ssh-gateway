"""Tool-level scope enforcement for MCP Gateway.

ACCESS_PROFILES — named capability bundles for different operating modes.
TOOL_SCOPES — mapping from tool name to list of required scopes (fail-closed).
"""

from __future__ import annotations

# Deliberately disjoint from existing mcp_ and OAuth token formats.
# Prefix reserves a deny namespace; it is not proof of authentication.
MAIL_TOKEN_PREFIX = "mcp-mail-v1_"

ACCESS_PROFILES: dict[str, list[str]] = {
    "viewer": [
        "mcp:read",
        "mcp:repo",
        "mcp:docs",
    ],
    "operator": [
        "mcp:read",
        "mcp:project",
        "mcp:handoff",
        "mcp:repo",
        "mcp:docs",
    ],
    "agent-runner": [
        "mcp:read",
        "mcp:project",
        "mcp:handoff",
        "mcp:agent-run",
        "mcp:repo",
        "mcp:docs",
    ],
    "infra": [
        "mcp:read",
        "mcp:docker",
        "mcp:docker:admin",
        "mcp:postgres",
        "mcp:repo",
    ],
    "mcp_client_safe": [
        "mcp:read",
        "mcp:project",
        "mcp:repo",
        "mcp:docs",
    ],
    "full": [
        "mcp:read",
        "mcp:project",
        "mcp:handoff",
        "mcp:agent-run",
        "mcp:execute",
        "mcp:repo",
        "mcp:docker",
        "mcp:docker:admin",
        "mcp:postgres",
        "mcp:docs",
        "mcp:admin",
    ],
}

TOOL_SCOPES: dict[str, list[str]] = {
    # ops — mcp:read / mcp:execute
    "health": ["mcp:read"],
    "service_http_probe": ["mcp:read"],
    "service_tcp_probe": ["mcp:read"],
    "probe_http": ["mcp:read"],
    "probe_tcp": ["mcp:read"],
    "tools_manifest": ["mcp:read"],
    "gateway_catalog": ["mcp:read"],
    "gateway_skill": ["mcp:read"],
    "invalidate_schema_cache": ["mcp:read"],
    "project_list": ["mcp:read"],
    "scan_command": ["mcp:read", "mcp:project"],
    "scan_file": ["mcp:read", "mcp:project"],
    "explain_pattern": ["mcp:read"],
    "list_sessions": ["mcp:read"],
    "session_health": ["mcp:read"],
    "execute_restricted": ["mcp:execute"],
    "execute_argv": ["mcp:execute"],
    "execute_diagnostic": ["mcp:execute"],
    "list_ssh_targets": ["mcp:read"],
    "execute_target_argv": ["mcp:execute", "mcp:admin"],
    "job_status": ["mcp:read"],
    "job_result": ["mcp:read"],
    "job_cancel": ["mcp:agent-run"],
    "wait_job": ["mcp:read"],
    "job_wait": ["mcp:read"],
    "repo_status": ["mcp:read"],
    "self_test": ["mcp:read"],
    "latency_report": ["mcp:read"],
    "diagnostics_latency": ["mcp:read"],
    # project — mcp:project
    "info": ["mcp:read", "mcp:project"],
    "working_directory": ["mcp:project"],
    "git_write_capabilities": ["mcp:read", "mcp:project"],
    "git_status": ["mcp:project"],
    "git_add": ["mcp:project"],
    "git_set_gitlink": ["mcp:project"],
    "git_commit": ["mcp:project"],
    "git_create_branch": ["mcp:project"],
    "git_fetch_ref": ["mcp:project"],
    "git_refresh_branch_to_head": ["mcp:project"],
    "git_switch_existing_branch": ["mcp:project"],
    "git_sync_source_checkout": ["mcp:project"],
    "git_update_branch_by_merge": ["mcp:project"],
    "git_push": ["mcp:project"],
    "recent_commits": ["mcp:project"],
    "git_diff_stat": ["mcp:project"],
    "git_diff": ["mcp:project"],
    "git_diff_cached": ["mcp:project"],
    "show_changes": ["mcp:project"],
    "show_file_diff": ["mcp:project"],
    "run_tests": ["mcp:project"],
    "run_lint": ["mcp:project"],
    "run_compileall": ["mcp:project"],
    "run_pytest": ["mcp:project"],
    "run_ruff": ["mcp:project"],
    "run_mypy": ["mcp:project"],
    "read_file": ["mcp:project"],
    "search_text": ["mcp:project"],
    "find_files": ["mcp:project"],
    "list_files": ["mcp:read", "mcp:project"],
    "tree": ["mcp:project"],
    "list_tree": ["mcp:read", "mcp:project"],
    "remotes": ["mcp:project"],
    "current_branch": ["mcp:project"],
    "commit_head": ["mcp:project"],
    "apply_patch": ["mcp:project"],
    # handoff — mcp:handoff
    "read_handoff": ["mcp:handoff"],
    "show_handoff_status": ["mcp:handoff"],
    "write_handoff_plan": ["mcp:handoff"],
    "write_agent_task": ["mcp:handoff"],
    "read_agent_status": ["mcp:handoff"],
    "read_agent_report": ["mcp:handoff"],
    "read_agent_diff": ["mcp:handoff"],
    "read_agent_log": ["mcp:handoff"],
    "read_agent_artifact": ["mcp:handoff"],
    "agent_status": ["mcp:handoff"],
    "inspect_agent_task": ["mcp:handoff"],
    "list_agent_tasks": ["mcp:handoff"],
    "cancel_agent_task": ["mcp:agent-run", "mcp:handoff"],
    "retry_agent_task": ["mcp:agent-run", "mcp:handoff"],
    "archive_agent_task": ["mcp:handoff"],
    # Supervisor-only integration primitives. These are exposed only in
    # mcp_client_write mode and require the admin capability.
    "supervisor_integrate_file": ["mcp:admin"],
    "supervisor_recover_integrations": ["mcp:admin"],
    "supervisor_register_project": ["mcp:admin"],
    "supervisor_repair_project_git_metadata": ["mcp:project", "mcp:admin"],
    "supervisor_reconcile_candidate_registry": ["mcp:admin"],
    "supervisor_unregister_project": ["mcp:admin"],
    "prepare_candidate_clone": ["mcp:repo", "mcp:admin"],
    "candidate_preparation_status": ["mcp:repo", "mcp:admin"],
    "candidate_preparation_cancel": ["mcp:repo", "mcp:admin"],
    "candidate_adopt": ["mcp:repo", "mcp:admin"],
    "candidate_reconcile_lineage": ["mcp:repo", "mcp:admin"],
    "candidate_cleanup": ["mcp:repo", "mcp:admin"],
    "candidate_archive_terminal_legacy_handoff": ["mcp:admin"],
    "candidate_discard_untracked_file": ["mcp:repo", "mcp:admin"],
    "candidate_discard_untracked_files": ["mcp:repo", "mcp:admin"],
    "candidate_preserve_delivery_plan": ["mcp:repo", "mcp:admin"],
    "candidate_cleanup_abort_legacy_prepared": ["mcp:admin"],
    "candidate_verifier_retention_inventory": ["mcp:repo", "mcp:admin"],
    "candidate_orphan_finalize": ["mcp:repo", "mcp:admin"],
    "fleet_status": ["mcp:agent-run", "mcp:admin"],
    "fleet_reconcile_unbound": ["mcp:agent-run", "mcp:admin"],
    # agent-run — mcp:agent-run
    "run_opencode": ["mcp:agent-run"],
    "run_agent": ["mcp:agent-run"],
    "run_agents": ["mcp:agent-run"],
    # repo — mcp:repo
    "coord_inbox": ["mcp:repo"],
    "coord_board": ["mcp:repo"],
    "coord_open": ["mcp:repo"],
    "coord_create": ["mcp:repo"],
    "coord_reply": ["mcp:repo"],
    "coord_accept": ["mcp:repo"],
    "coord_update": ["mcp:repo"],
    "coord_close": ["mcp:repo", "mcp:admin"],
    "gitea_get_repo": ["mcp:repo"],
    "gitea_list_branches": ["mcp:repo"],
    "gitea_list_commits": ["mcp:repo"],
    "gitea_list_commit_statuses": ["mcp:repo"],
    "gitea_get_file": ["mcp:repo"],
    "gitea_list_issues": ["mcp:repo"],
    "gitea_get_issue": ["mcp:repo"],
    "gitea_list_repo_labels": ["mcp:repo"],
    "gitea_list_issue_comments": ["mcp:repo"],
    "gitea_list_pull_requests": ["mcp:repo"],
    "gitea_get_pull_request": ["mcp:repo"],
    "gitea_get_branch_protection": ["mcp:repo"],
    "gitea_create_pull_request": ["mcp:repo", "mcp:admin"],
    "gitea_merge_pull_request": ["mcp:repo", "mcp:admin"],
    "gitea_rerun_action_run": ["mcp:repo", "mcp:admin"],
    "gitea_rerun_action_job": ["mcp:repo", "mcp:admin"],
    "gitea_dispatch_workflow": ["mcp:repo", "mcp:admin"],
    "gitea_workflow_dispatch_status": ["mcp:repo", "mcp:admin"],
    "gitea_cancel_action_run": ["mcp:repo", "mcp:admin"],
    "gitea_create_branch_at_sha": ["mcp:repo", "mcp:admin"],
    "gitea_set_default_branch": ["mcp:repo", "mcp:admin"],
    "gitea_set_branch_protection": ["mcp:repo", "mcp:admin"],
    "gitea_delete_branch_protection": ["mcp:repo", "mcp:admin"],
    "gitea_actions_secret_source_status": ["mcp:repo", "mcp:admin"],
    "gitea_provision_actions_secret": ["mcp:repo", "mcp:admin"],
    "gitea_create_repo_label": ["mcp:repo", "mcp:admin"],
    "gitea_add_issue_label": ["mcp:repo", "mcp:admin"],
    "gitea_close_issue": ["mcp:repo", "mcp:admin"],
    "gitea_reopen_issue": ["mcp:repo", "mcp:admin"],
    "gitea_close_pull_request": ["mcp:repo", "mcp:admin"],
    "gitea_delete_branch": ["mcp:repo", "mcp:admin"],
    "gitea_materialize_task_candidate": ["mcp:repo", "mcp:admin"],
    "gitea_push_local_ref": ["mcp:repo", "mcp:admin"],
    "gitea_push_verified_commit": ["mcp:repo", "mcp:admin"],
    "gitea_list_action_runs": ["mcp:repo"],
    "gitea_get_action_run": ["mcp:repo"],
    "gitea_list_action_run_artifacts": ["mcp:repo"],
    "gitea_list_action_run_jobs": ["mcp:repo"],
    "gitea_list_action_jobs": ["mcp:repo"],
    "gitea_get_action_job_logs": ["mcp:repo"],
    "gitea_list_workflows": ["mcp:repo"],
    "project_release_guide": ["mcp:repo", "mcp:docker"],
    "github_get_repo": ["mcp:repo"],
    "github_list_branches": ["mcp:repo"],
    "github_list_commits": ["mcp:repo"],
    "github_get_file": ["mcp:repo"],
    "github_list_issues": ["mcp:repo"],
    "github_get_issue": ["mcp:repo"],
    "github_list_pull_requests": ["mcp:repo"],
    "github_get_pull_request": ["mcp:repo"],
    # docker — mcp:docker
    "docker_ps": ["mcp:docker"],
    "docker_images": ["mcp:docker"],
    "docker_inspect": ["mcp:docker"],
    "docker_network_ls": ["mcp:docker"],
    "docker_network_inspect": ["mcp:docker"],
    "docker_logs": ["mcp:docker"],
    "docker_stats": ["mcp:docker"],
    "docker_site_audit_deploy_status": ["mcp:docker"],
    "docker_site_audit_crm_ingress_readiness": ["mcp:docker"],
    "docker_compose_ps": ["mcp:docker"],
    "docker_compose_services": ["mcp:docker"],
    # docker write operations (Session 160) — mcp:docker
    "docker_start": ["mcp:docker"],
    "docker_stop": ["mcp:docker"],
    "docker_restart": ["mcp:docker"],
    "docker_compose_up": ["mcp:docker"],
    "docker_compose_one_shot": ["mcp:docker:admin"],
    "docker_compose_restart": ["mcp:docker"],
    "docker_compose_build": ["mcp:docker"],
    "docker_compose_logs": ["mcp:docker"],
    # dangerous docker operations (Session 164) — mcp:docker
    "docker_rm": ["mcp:docker"],
    "docker_compose_down": ["mcp:docker"],
    "docker_prune": ["mcp:docker"],
    "confirm_operation": ["mcp:docker"],
    "docker_pending_actions": ["mcp:docker"],
    # docker admin operations (Session 165) — mcp:docker:admin
    "docker_exec": ["mcp:docker:admin"],
    "docker_run": ["mcp:docker:admin"],
    "docker_rmi": ["mcp:docker:admin"],
    "docker_volume_rm": ["mcp:docker:admin"],
    "docker_deploy_contract": ["mcp:docker:admin"],
    "docker_prepare_site_audit_lkg_recovery": ["mcp:docker:admin"],
    "docker_deploy_site_audit": ["mcp:docker:admin"],
    "docker_provision_site_audit_crm": ["mcp:docker:admin"],
    "docker_deploy_xloud": ["mcp:docker:admin"],
    "docker_recover_deployment": ["mcp:docker:admin"],
    "docker_recovery_catalog": ["mcp:docker"],
    "docker_deploy_content_harvester": ["mcp:docker:admin"],
    "docker_migrate_content_harvester": ["mcp:docker:admin"],
    # postgres — mcp:postgres
    "postgres_health": ["mcp:postgres"],
    "postgres_list_schemas": ["mcp:postgres"],
    "postgres_list_tables": ["mcp:postgres"],
    "postgres_describe_table": ["mcp:postgres"],
    "postgres_select": ["mcp:postgres"],
    "postgres_vector_status": ["mcp:postgres"],
    # docs — mcp:docs
    "resolve_library_id": ["mcp:docs"],
    "query_docs": ["mcp:docs"],
    # workspace write — mcp:project
    "site_asset_transfer": ["mcp:project"],
    "site_media_pipeline": ["mcp:project"],
    "workspace_file_write": ["mcp:project"],
    "workspace_file_edit": ["mcp:project"],
    "workspace_apply_patch": ["mcp:project"],
    "workspace_apply_tree": ["mcp:project"],
    # workspace preview/verify — mcp:project
    "workspace_preview_write": ["mcp:project"],
    "workspace_preview_edit": ["mcp:project"],
    "workspace_preview_patch": ["mcp:project"],
    "workspace_verify": ["mcp:project"],
    "todo_backlog_upsert": ["mcp:project"],
}

FLEET_ROUTE_SCOPES: dict[str, list[str]] = {
    "/mcp/gitea": ["mcp:repo"],
    "/mcp/github": ["mcp:repo"],
    "/mcp/docker": ["mcp:docker"],
    "/mcp/postgres": ["mcp:postgres"],
    "/mcp/context7": ["mcp:docs"],
}

FAIL_CLOSED_SCOPE = "mcp:admin"


def get_required_scopes(tool_name: str) -> list[str]:
    """Return required scopes for a tool.

    Unknown tools get [FAIL_CLOSED_SCOPE] (= only full profile).
    """
    return TOOL_SCOPES.get(tool_name, [FAIL_CLOSED_SCOPE])


def get_profile_scopes(profile: str) -> list[str]:
    """Return scopes for a named access profile.

    Fail-closed: an unrecognized profile (typo in MCP_EXTRA_TOKENS_JSON,
    MCP_ACCESS_PROFILE, a token-CLI --profile argument, etc.) used to
    silently fall back to "operator"'s scopes -- a misconfigured token
    intended to be low-privilege could end up granted mcp:project/
    mcp:handoff/etc. with nothing to notice. Every call site here is
    either startup-time config resolution or an explicit admin action
    (mcp_token_cli.py), so raising is safe -- it fails the process/command
    loudly instead of granting scopes nobody asked for.
    """
    try:
        return list(ACCESS_PROFILES[profile])
    except KeyError:
        valid = ", ".join(sorted(ACCESS_PROFILES))
        raise ValueError(
            f"Unknown access profile {profile!r}; expected one of: {valid}"
        ) from None


def has_required_scope(token_scopes: list[str], tool_name: str) -> bool:
    """Check if token scopes satisfy tool's requirements.

    A tool's entry in TOOL_SCOPES lists every scope it needs — e.g.
    list_files: ["mcp:read", "mcp:project"] means both, not either.
    Every profile that grants "mcp:project" also grants "mcp:read", so an
    any()-based check here made the "mcp:project" half of any such
    requirement meaningless: a token with only "mcp:read" (e.g. the
    "viewer" profile, which explicitly excludes "mcp:project") satisfied
    the check for every multi-scope tool through "mcp:read" alone.
    Confirmed live: viewer could call list_files/info/scan_command despite
    never being granted mcp:project. This is the real, active enforcement
    path for the public ChatGPT-facing server (mcp_client_remote/server.py).
    """
    required = get_required_scopes(tool_name)
    return all(s in token_scopes for s in required)


def check_fleet_route(path: str, token_scopes: list[str]) -> tuple[bool, str | None]:
    """Check if token scopes allow access to a fleet route.

    Returns (allowed, matched_scope_or_None).
    """
    for route_prefix, required_scopes in FLEET_ROUTE_SCOPES.items():
        if path.startswith(route_prefix):
            allowed = any(s in token_scopes for s in required_scopes)
            return allowed, required_scopes[0] if not allowed else None
    return True, None


def extract_tool_from_body(body: bytes) -> str | None:
    """Extract tool name from a JSON-RPC tools/call request body.

    Returns None if not a tools/call request (e.g. initialize, tools/list).
    """
    import json

    try:
        data = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    method = data.get("method")
    if method != "tools/call":
        return None
    params = data.get("params")
    if not isinstance(params, dict):
        return None
    return params.get("name")