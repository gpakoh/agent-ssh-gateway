#!/usr/bin/env python3
"""Streamable HTTP MCP route discovery spike (Phase 18B PR1).

Purpose: replace the Phase 18A design doc's source-inspection-only
claims about `FastMCP.streamable_http_app()` (docs/superpowers/specs/
2026-07-26-private-streamable-http-mcp-transport.md, sections 4 and 9)
with empirical evidence — real routes, real methods, real HTTP status
codes, real response headers — gathered by actually building the app
and firing real requests at it, not by reading SDK source alone.

This is a one-shot discovery script, not an entrypoint:

  - No bearer-token middleware, no Origin-validation middleware are
    added here. The app is served bare. Auth/Origin wiring is PR2's
    job (scripts/mcp_streamable_http_serve.py), which will reuse
    BearerAuthMiddleware/OriginValidationMiddleware from
    mcp_sse_serve.py exactly as this script's findings dictate.
  - The HTTP server it starts is ephemeral: bound to 127.0.0.1 on a
    freshly-allocated free port, for the duration of this process
    only, torn down before exit. Nothing is left listening, nothing
    is added to Docker Compose or systemd.
  - No gateway credential (GATEWAY_URL / GATEWAY_API_KEY /
    GATEWAY_AGENT_TOKEN) is required or read. Building the FastMCP
    instance and its Streamable HTTP app does not need a live
    gateway — only the `health` tool's own call would, and this
    script never calls any tool.
  - Requires the same safe-mode preconditions as every other MCP
    entrypoint in this repo (MCP_GATEWAY_TOOL_MODE=mcp_client,
    MCP_CLIENT_SAFE_MODE=true), reusing require_safe_mode() from
    mcp_sse_serve.py rather than re-implementing the check.

Run directly:
    MCP_GATEWAY_TOOL_MODE=mcp_client MCP_CLIENT_SAFE_MODE=true \
        python3 scripts/mcp_streamable_http_route_probe.py

All findings are printed to stderr as JSON (routes, methods, and the
raw probe results for GET/POST/DELETE /mcp) — this printed output is
the evidence artifact for PR2/PR3 to build against, not an assumption.
"""

from __future__ import annotations

import importlib
import io
import json
import logging
import re
import socket
import sys
import threading
import time
import warnings
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
MCP_SERVER_DIR = ROOT / "examples" / "mcp_server"

for _p in (str(MCP_SERVER_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from scripts.mcp_sse_serve import (  # noqa: E402
    ConfigError,
    _extend_sdk_transport_security,
    _force_fastmcp_auth_unwired,
    discover_routes,
    require_safe_mode,
)

_SECRET_LIKE = re.compile(r"[A-Za-z0-9_\-]{20,}")

# The original 10s startup deadline was found too tight on the shared
# Gitea runner pool under concurrent job load (consistently fine on
# GitHub's isolated VM and locally — timing out only there). 30s gives
# real headroom without masking a genuinely dead server, which is
# still detected immediately via thread liveness, not by waiting out
# the full deadline.
DEFAULT_STARTUP_TIMEOUT_SECONDS = 30.0


def _redact(s: str) -> str:
    return _SECRET_LIKE.sub("<REDACTED>", s)


class _ThreadResult:
    """Captures an exception raised inside the server's background
    thread, since a plain `threading.Thread` swallows it otherwise.
    """

    def __init__(self) -> None:
        self.exception: BaseException | None = None


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _load_streamable_mcp() -> Any:
    """Build a bare Streamable HTTP Starlette app — no auth, no Origin
    validation middleware of this script's own. Mirrors
    mcp_sse_serve.py's build_inner_app() import/reload pattern,
    swapping .sse_app() for .streamable_http_app().

    Always (re)imports examples.mcp_server.server fresh after forcing
    MCP_AUTH_MODE=token, for the same reason build_inner_app() does:
    a module already imported under the default MCP_AUTH_MODE=oauth
    would keep FastMCP's own OAuth auth wired despite this function's
    env override, since a plain `import` does not re-run module-level
    code for an already-imported module.

    `extra_allowed_origins` (added for PR2 reuse — scripts/
    mcp_streamable_http_serve.py) extends the mcp SDK's own
    transport_security allowlist exactly as mcp_sse_serve.py's
    build_inner_app() already does for SSE. Empty by default, so
    PR1's own route-discovery use (no auth/Origin wiring at all) is
    completely unaffected.
    """
    require_safe_mode()
    _force_fastmcp_auth_unwired()

    module_name = "examples.mcp_server.server"
    if module_name in sys.modules:
        module = importlib.reload(sys.modules[module_name])
    else:
        module = importlib.import_module(module_name)
    return module


def _configure_transport(mcp_instance: Any, origins: frozenset[str], hosts: frozenset[str]) -> None:
    _extend_sdk_transport_security(mcp_instance, origins)
    if hosts:
        settings = mcp_instance.settings.transport_security
        settings.allowed_hosts = list(settings.allowed_hosts) + sorted(hosts)


def build_streamable_http_app(
    extra_allowed_origins: frozenset[str] = frozenset(),
    extra_allowed_hosts: frozenset[str] = frozenset(),
) -> Any:
    module = _load_streamable_mcp()
    _configure_transport(module.mcp, extra_allowed_origins, extra_allowed_hosts)
    return module.mcp.streamable_http_app()


# Positive default inspection allowlist, independent of the bearer registry.
PRIVATE_INSPECTION_TOOLS = frozenset({
    "health", "project_list", "info", "read_file", "search_text", "find_files",
    "list_files", "tree", "list_tree", "git_status", "git_diff", "git_diff_stat",
    "git_diff_cached", "current_branch", "commit_head", "recent_commits",
    "gitea_get_repo", "gitea_list_branches", "gitea_list_commits", "gitea_get_file",
    "gitea_list_issues", "gitea_get_issue", "gitea_list_repo_labels", "gitea_list_issue_comments", "gitea_list_pull_requests",
    "gitea_get_pull_request", "gitea_list_action_runs", "gitea_get_action_run",
    "github_get_repo", "github_list_branches", "github_list_commits",
    "github_get_file", "github_list_issues", "github_get_issue",
    "github_list_pull_requests", "github_get_pull_request",
})


# Developer is a bounded engineering tool surface, not unrestricted shell or
# infrastructure administration. Existing tool-level policy still applies.
PRIVATE_DEVELOPER_TOOLS = PRIVATE_INSPECTION_TOOLS | frozenset({
    "git_write_capabilities", "working_directory", "remotes", "show_changes",
    "show_file_diff", "prepare_candidate_clone", "git_add", "git_commit",
    "git_create_branch", "git_fetch_ref", "git_refresh_branch_to_head",
    "git_switch_existing_branch", "git_update_branch_by_merge", "git_push",
    "workspace_file_write", "workspace_file_edit", "workspace_apply_patch",
    "workspace_apply_tree", "apply_patch", "workspace_verify",
    "run_tests", "run_lint", "run_compileall", "run_pytest", "run_ruff", "run_mypy",
    "gitea_list_commit_statuses", "gitea_get_branch_protection",
    "gitea_list_action_run_jobs", "gitea_list_action_jobs", "gitea_get_action_job_logs",
    "gitea_list_workflows", "gitea_create_pull_request", "gitea_merge_pull_request",
    "gitea_push_verified_commit", "gitea_rerun_action_run", "gitea_rerun_action_job",
    "gitea_dispatch_workflow", "gitea_workflow_dispatch_status",
    "gitea_close_pull_request", "gitea_delete_branch",
    "coord_inbox", "coord_board", "coord_open", "coord_create", "coord_reply",
    "coord_accept", "coord_update", "read_handoff", "write_handoff_plan",
    "show_handoff_status", "todo_backlog_upsert",
})


def build_private_streamable_http_apps(
    origins: frozenset[str], hosts: frozenset[str], profile: str = "readonly"
) -> tuple[Any, Any]:
    """Two independent SDK tool registries and session managers, one process."""
    from mcp.server.fastmcp import FastMCP

    module = _load_streamable_mcp()
    primary = module.mcp
    if profile not in {"readonly", "developer", "full"}:
        raise ConfigError("invalid private MCP client profile")
    private = FastMCP(f"agent-ssh-gateway-private-{profile}", lifespan=module._mcp_lifespan)
    allowed = PRIVATE_DEVELOPER_TOOLS if profile == "developer" else PRIVATE_INSPECTION_TOOLS
    # Reuse only the live registered audited callables. Full never adds a
    # tool unavailable to the bearer registry or disables its runtime gates.
    for tool in primary._tool_manager.list_tools():
        if profile == "full" or tool.name in allowed:
            private.add_tool(
                tool.fn, name=tool.name, description=tool.description,
                annotations=tool.annotations,
            )
    _configure_transport(primary, origins, hosts)
    _configure_transport(private, origins, hosts)
    return primary.streamable_http_app(), private.streamable_http_app()


def discover_methods(app: Any) -> list[dict[str, Any]]:
    """Return path + accepted-methods info read directly off the
    Starlette route objects — not assumed from the spec's prose.
    """
    found = []
    for route in app.routes:
        methods = getattr(route, "methods", None)
        found.append(
            {
                "route_class": type(route).__name__,
                "path": getattr(route, "path", None),
                "methods": sorted(methods) if methods else None,
            }
        )
    return found


def _wait_for_started(
    server: Any,
    thread: threading.Thread,
    result: _ThreadResult,
    log_buffer: io.StringIO,
    timeout: float,
) -> None:
    """Poll `server.started` with exponential backoff (not a tight
    busy-loop) until it goes True, the thread dies, or `timeout`
    elapses.

    A dead thread raises immediately — there is no reason to wait out
    the rest of the deadline once the server process is gone. Both
    failure messages include the captured startup exception (if any)
    and any warning/error-level uvicorn log output, redacted, so a CI
    failure is diagnosable without a second run.
    """
    deadline = time.monotonic() + timeout
    delay = 0.02
    max_delay = 0.5
    while time.monotonic() < deadline:
        if server.started:
            return
        if not thread.is_alive():
            raise RuntimeError(
                "ephemeral Streamable HTTP server thread exited before starting"
                f" — captured exception: {_redact(repr(result.exception))};"
                f" log output: {_redact(log_buffer.getvalue())}"
            )
        time.sleep(delay)
        delay = min(delay * 1.5, max_delay)

    raise RuntimeError(
        f"ephemeral Streamable HTTP server did not start within {timeout}s"
        f" — thread alive: {thread.is_alive()};"
        f" log output: {_redact(log_buffer.getvalue())}"
    )


def _run_server_suppressing_deprecation_warnings(server: Any) -> None:
    """Run `server.run()` with DeprecationWarning promotion to a fatal
    exception scoped out, for the duration of this call only.

    Root cause (Phase 18B PR1 Gitea CI blocker): some installed
    uvicorn[standard]/websockets version combinations emit a
    DeprecationWarning (e.g. "websockets.legacy is deprecated") purely
    from uvicorn's optional websocket protocol support initializing —
    even for a plain-HTTP app that never opens a websocket connection.
    Under a strict ambient warning filter (this repo's own pytest
    config uses `filterwarnings=["error"]`), that warning is promoted
    to a real exception at the exact point it's raised, which — before
    this fix — was indistinguishable from a genuine startup crash to
    the caller. Not reproducible with the locally pinned
    uvicorn/websockets versions; observed only on the shared Gitea CI
    runner, which is why this is a code-level fix rather than a
    version pin.

    `warnings.catch_warnings()` is not thread-safe against *other*
    threads concurrently mutating the global filter list, but nothing
    else in this script's own code does so during a probe run.
    """
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        server.run()


def run_ephemeral_server(
    app: Any,
    host: str,
    port: int,
    *,
    startup_timeout: float = DEFAULT_STARTUP_TIMEOUT_SECONDS,
) -> tuple[Any, threading.Thread]:
    """Start uvicorn in a background thread for the probe's duration
    only. Caller must call stop_ephemeral_server() before exit.

    `startup_timeout` is a keyword-only parameter (not hardcoded)
    specifically so a slower CI runner can be given more headroom, and
    so tests can exercise the failure path without waiting out the
    real default.
    """
    import uvicorn

    config = uvicorn.Config(app, host=host, port=port, log_level="warning")
    server = uvicorn.Server(config)

    log_buffer = io.StringIO()
    log_handler = logging.StreamHandler(log_buffer)
    log_handler.setLevel(logging.WARNING)
    uvicorn_logger = logging.getLogger("uvicorn.error")
    uvicorn_logger.addHandler(log_handler)

    result = _ThreadResult()

    def _run() -> None:
        try:
            _run_server_suppressing_deprecation_warnings(server)
        except BaseException as exc:  # noqa: BLE001 - must capture, thread swallows otherwise
            result.exception = exc

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()

    try:
        _wait_for_started(server, thread, result, log_buffer, startup_timeout)
    finally:
        uvicorn_logger.removeHandler(log_handler)

    return server, thread


def stop_ephemeral_server(server: Any, thread: threading.Thread) -> None:
    server.should_exit = True
    thread.join(timeout=10.0)


def probe(base_url: str) -> dict[str, Any]:
    """Fire the three real HTTP probes required by this PR and return
    the actual observed status/headers — never assumed values.
    """
    import httpx

    results: dict[str, Any] = {}
    accept = "application/json, text/event-stream"

    with httpx.Client(timeout=5.0) as client:
        try:
            r = client.get(f"{base_url}/mcp", headers={"Accept": accept})
            results["GET /mcp"] = {
                "status": r.status_code,
                "content_type": r.headers.get("content-type"),
                "mcp_session_id": r.headers.get("mcp-session-id"),
            }
        except httpx.HTTPError as exc:
            results["GET /mcp"] = {"error": str(exc)}

        try:
            r = client.post(
                f"{base_url}/mcp",
                json={"not": "a-valid-jsonrpc-request"},
                headers={"Accept": accept, "Content-Type": "application/json"},
            )
            results["POST /mcp (malformed body)"] = {
                "status": r.status_code,
                "content_type": r.headers.get("content-type"),
                "mcp_session_id": r.headers.get("mcp-session-id"),
            }
        except httpx.HTTPError as exc:
            results["POST /mcp (malformed body)"] = {"error": str(exc)}

        try:
            r = client.request("DELETE", f"{base_url}/mcp", headers={"Accept": accept})
            results["DELETE /mcp (no session header)"] = {
                "status": r.status_code,
                "content_type": r.headers.get("content-type"),
            }
        except httpx.HTTPError as exc:
            results["DELETE /mcp (no session header)"] = {"error": str(exc)}

    return results


def run_probe(*, startup_timeout: float = DEFAULT_STARTUP_TIMEOUT_SECONDS) -> dict[str, Any]:
    """Build the app, discover routes/methods, run the ephemeral
    server, fire the probes, tear the server down. Returns a single
    evidence dict — used both by __main__ and by the contract test.
    """
    app = build_streamable_http_app()

    routes = discover_routes(app)
    methods = discover_methods(app)

    host = "127.0.0.1"
    port = find_free_port()
    server, thread = run_ephemeral_server(app, host, port, startup_timeout=startup_timeout)
    try:
        probe_results = probe(f"http://{host}:{port}")
    finally:
        stop_ephemeral_server(server, thread)

    return {
        "routes": routes,
        "methods": methods,
        "probe_results": probe_results,
    }


def main() -> int:
    try:
        evidence = run_probe()
    except ConfigError as exc:
        print(f"mcp_streamable_http_route_probe: refusing to start: {exc}", file=sys.stderr)
        return 1

    print("=== Streamable HTTP route discovery (empirical, PR1) ===", file=sys.stderr)
    print(_redact(json.dumps(evidence, indent=2)), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
