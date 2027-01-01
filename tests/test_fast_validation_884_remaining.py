"""Fast validation for remaining slow control-plane surfaces (#884).

Every invalid input must return a typed INVALID_INPUT error before any
client construction, token/scope read, registry lookup, or network I/O.
Valid inputs must still reach the next stage (confirmation creation, a
client call, or the existing auth/dependency error).
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

EXAMPLES_DIR = Path(__file__).resolve().parents[1] / "examples"
MCP_SERVER_DIR = EXAMPLES_DIR / "mcp_server"
sys.path.insert(0, str(MCP_SERVER_DIR))
sys.path.insert(0, str(EXAMPLES_DIR.parent))

from examples.mcp_client_remote.fleet.docker_client import DockerClient  # noqa: E402
from examples.mcp_server.docker_confirm import ConfirmStore  # noqa: E402
from examples.mcp_server.mcp_infra.adapters import (  # noqa: E402
    context7 as context7_adapter,
)
from examples.mcp_server.mcp_infra.adapters import (  # noqa: E402
    coordination_adapter as coordination_adapter,
)
from examples.mcp_server.mcp_infra.adapters import docker as docker_adapter  # noqa: E402
from examples.mcp_server.mcp_infra.adapters import postgres as postgres_adapter  # noqa: E402
from examples.mcp_server.mcp_infra.adapters import (  # noqa: E402
    workflow_dispatch as workflow_dispatch_adapter,
)


def _real_validators_client() -> MagicMock:
    """MagicMock whose sync validators delegate to a real DockerClient."""
    real = DockerClient()
    client = MagicMock()
    client._validate_container_name.side_effect = real._validate_container_name
    client._validate_prune_type.side_effect = real._validate_prune_type
    client._validate_exec_argv.side_effect = real._validate_exec_argv
    client._validate_run_image.side_effect = real._validate_run_image
    client._validate_classifier_sha.side_effect = real._validate_classifier_sha
    client._validate_classifier_prompt.side_effect = real._validate_classifier_prompt
    client._validate_classifier_timeout.side_effect = real._validate_classifier_timeout
    client._classifier_build_argv.side_effect = real._classifier_build_argv
    return client


@pytest.fixture
def confirm_store(monkeypatch: pytest.MonkeyPatch) -> ConfirmStore:
    store = ConfirmStore()
    monkeypatch.setattr(docker_adapter, "_confirm_store", lambda: store)
    monkeypatch.setattr(docker_adapter, "_get_confirmation_owner_fingerprint", lambda: None)
    return store


def _assert_invalid(result: dict, field: str) -> None:
    assert result["ok"] is False, result
    assert result["error"]["code"] == "INVALID_INPUT", result
    assert result["error"]["retryable"] is False, result
    assert result["error"]["details"]["field"] == field, result


# ── docker_stop / docker_restart ──────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["docker_stop", "docker_restart"])
@pytest.mark.parametrize("bad_container", [None, 123, "", "   ", ["web"], True])
async def test_stop_restart_container_invalid_before_client(
    monkeypatch: pytest.MonkeyPatch, tool_name: str, bad_container: object
) -> None:
    with patch.object(
        docker_adapter, "_docker_client", side_effect=AssertionError("network client constructed")
    ):
        result = await getattr(docker_adapter, tool_name)(bad_container, timeout=10)
    _assert_invalid(result, "container")


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["docker_stop", "docker_restart"])
@pytest.mark.parametrize("bad_timeout", [True, False, "10", 10.5, None, 0, -1, 121])
async def test_stop_restart_timeout_invalid_before_client(
    monkeypatch: pytest.MonkeyPatch, tool_name: str, bad_timeout: object
) -> None:
    with patch.object(
        docker_adapter, "_docker_client", side_effect=AssertionError("network client constructed")
    ):
        result = await getattr(docker_adapter, tool_name)("web", timeout=bad_timeout)
    _assert_invalid(result, "timeout")
    assert "expected" in result["error"]["details"]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["docker_stop", "docker_restart"])
async def test_stop_restart_valid_input_creates_confirmation(
    monkeypatch: pytest.MonkeyPatch, confirm_store: ConfirmStore, tool_name: str
) -> None:
    monkeypatch.setattr(docker_adapter, "_docker_client", _real_validators_client)
    result = await getattr(docker_adapter, tool_name)("web", timeout=17)
    assert result["ok"] is True, result
    assert result["result"]["status"] == "confirmation_required"
    action = confirm_store._actions[result["result"]["action_id"]]
    assert action.tool == tool_name
    assert action.kwargs == {"container": "web", "timeout": 17}


@pytest.mark.asyncio
async def test_stop_restart_bad_container_format_preserves_client_validation(
    monkeypatch: pytest.MonkeyPatch, confirm_store: ConfirmStore
) -> None:
    # Pure pre-validation only covers type/emptiness; the regex check still
    # lives in the client and raises ValueError, as before this change.
    monkeypatch.setattr(docker_adapter, "_docker_client", _real_validators_client)
    with pytest.raises(ValueError):
        await docker_adapter.docker_stop("bad;name", timeout=10)
    assert not confirm_store._actions


# ── docker_rm ─────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_container", [None, 123, "", "   ", ["web"]])
async def test_docker_rm_container_invalid_before_client(bad_container: object) -> None:
    with patch.object(
        docker_adapter, "_docker_client", side_effect=AssertionError("network client constructed")
    ):
        result = await docker_adapter.docker_rm(bad_container, force=False)
    _assert_invalid(result, "container")


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_force", [1, 0, "yes", None, 1.0])
async def test_docker_rm_force_invalid_before_client(bad_force: object) -> None:
    with patch.object(
        docker_adapter, "_docker_client", side_effect=AssertionError("network client constructed")
    ):
        result = await docker_adapter.docker_rm("web", force=bad_force)
    _assert_invalid(result, "force")


@pytest.mark.asyncio
async def test_docker_rm_valid_input_creates_confirmation(
    monkeypatch: pytest.MonkeyPatch, confirm_store: ConfirmStore
) -> None:
    monkeypatch.setattr(docker_adapter, "_docker_client", _real_validators_client)
    result = await docker_adapter.docker_rm("web", force=True)
    assert result["ok"] is True, result
    assert result["result"]["status"] == "confirmation_required"
    action = confirm_store._actions[result["result"]["action_id"]]
    assert action.kwargs == {"container": "web", "force": True}


# ── docker_prune ──────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_type", [None, 123, "", "containers", "bogus", "CONTAINER", "container ", True]
)
async def test_docker_prune_type_invalid_before_scopes_and_client(bad_type: object) -> None:
    with (
        patch.object(docker_adapter, "_get_token_scopes", side_effect=AssertionError("scope read")),
        patch.object(
            docker_adapter,
            "_docker_client",
            side_effect=AssertionError("network client constructed"),
        ),
    ):
        result = await docker_adapter.docker_prune(type=bad_type)
    _assert_invalid(result, "type")
    assert result["error"]["details"]["allowed_values"] == [
        "container",
        "image",
        "network",
        "system",
        "volume",
    ]


@pytest.mark.asyncio
async def test_docker_prune_volume_without_admin_keeps_scope_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(docker_adapter, "_get_token_scopes", lambda: [])
    with patch.object(
        docker_adapter, "_docker_client", side_effect=AssertionError("network client constructed")
    ):
        result = await docker_adapter.docker_prune(type="volume")
    assert result["ok"] is False
    assert result["error"]["code"] == "DOCKER_ADMIN_SCOPE_REQUIRED"


@pytest.mark.asyncio
async def test_docker_prune_valid_type_creates_confirmation(
    monkeypatch: pytest.MonkeyPatch, confirm_store: ConfirmStore
) -> None:
    monkeypatch.setattr(docker_adapter, "_get_token_scopes", lambda: [])
    monkeypatch.setattr(docker_adapter, "_docker_client", _real_validators_client)
    result = await docker_adapter.docker_prune(type="container")
    assert result["ok"] is True, result
    action = confirm_store._actions[result["result"]["action_id"]]
    assert action.kwargs == {"type": "container"}


@pytest.mark.asyncio
async def test_docker_prune_admin_type_creates_confirmation(
    monkeypatch: pytest.MonkeyPatch, confirm_store: ConfirmStore
) -> None:
    monkeypatch.setattr(docker_adapter, "_get_token_scopes", lambda: ["mcp:docker:admin"])
    monkeypatch.setattr(docker_adapter, "_docker_client", _real_validators_client)
    result = await docker_adapter.docker_prune(type="volume")
    assert result["ok"] is True, result
    action = confirm_store._actions[result["result"]["action_id"]]
    assert action.kwargs == {"type": "volume"}


# ── docker_ps / docker_images / docker_stats pagination ───────────


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["docker_ps", "docker_images", "docker_stats"])
@pytest.mark.parametrize("bad_limit", [True, False, "10", 2.5, None, 0, -1, 501])
async def test_docker_list_limit_invalid_before_client(tool_name: str, bad_limit: object) -> None:
    with patch.object(
        docker_adapter, "_docker_client", side_effect=AssertionError("network client constructed")
    ):
        result = await getattr(docker_adapter, tool_name)(limit=bad_limit)
    _assert_invalid(result, "limit")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "method", "result_key"),
    [
        ("docker_ps", "ps", "containers"),
        ("docker_images", "images", "images"),
        ("docker_stats", "stats", "stats"),
    ],
)
async def test_docker_list_valid_limit_reaches_client(
    monkeypatch: pytest.MonkeyPatch, tool_name: str, method: str, result_key: str
) -> None:
    client = MagicMock()
    setattr(client, method, AsyncMock(return_value=[{"Name": "web"}]))
    client.last_truncated = False
    client.last_redacted = False
    monkeypatch.setattr(docker_adapter, "_docker_client", lambda: client)
    result = await getattr(docker_adapter, tool_name)(limit=10)
    assert result["ok"] is True, result
    assert result["result"][result_key] == [{"Name": "web"}]
    getattr(client, method).assert_awaited_once()


# ── docker_network_ls ─────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_limit", [True, "10", 2.5, None, 0, -1, 101, 501])
async def test_docker_network_ls_limit_invalid_before_client(bad_limit: object) -> None:
    with patch.object(
        docker_adapter, "_docker_client", side_effect=AssertionError("network client constructed")
    ):
        result = await docker_adapter.docker_network_ls(limit=bad_limit)
    _assert_invalid(result, "limit")


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_name", [123, "", "   ", True, ["web"]])
async def test_docker_network_ls_name_invalid_before_client(bad_name: object) -> None:
    with patch.object(
        docker_adapter, "_docker_client", side_effect=AssertionError("network client constructed")
    ):
        result = await docker_adapter.docker_network_ls(name=bad_name)
    _assert_invalid(result, "name")


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [None, "web"])
async def test_docker_network_ls_valid_input_reaches_client(
    monkeypatch: pytest.MonkeyPatch, name: object
) -> None:
    client = MagicMock()
    client.network_ls = AsyncMock(return_value=[{"name": "web"}])
    client.last_truncated = False
    monkeypatch.setattr(docker_adapter, "_docker_client", lambda: client)
    result = await docker_adapter.docker_network_ls(name=name, limit=10)
    assert result["ok"] is True, result
    client.network_ls.assert_awaited_once_with(name=name, limit=10)


# ── docker_exec (non-classifier) ──────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_timeout", [True, "30", 30.5, None, 0, -1, 301])
async def test_docker_exec_timeout_invalid_before_client(bad_timeout: object) -> None:
    with patch.object(
        docker_adapter, "_docker_client", side_effect=AssertionError("network client constructed")
    ):
        result = await docker_adapter.docker_exec("web", command=["ls"], timeout=bad_timeout)
    _assert_invalid(result, "timeout")


@pytest.mark.asyncio
async def test_docker_exec_valid_timeout_creates_confirmation(
    monkeypatch: pytest.MonkeyPatch, confirm_store: ConfirmStore
) -> None:
    monkeypatch.setattr(docker_adapter, "_docker_client", _real_validators_client)
    result = await docker_adapter.docker_exec("web", command=["ls"], timeout=30)
    assert result["ok"] is True, result
    action = confirm_store._actions[result["result"]["action_id"]]
    assert action.kwargs == {"container": "web", "command": ["ls"], "timeout": 30}


@pytest.mark.asyncio
async def test_docker_exec_classifier_timeout_still_classifier_denied(
    monkeypatch: pytest.MonkeyPatch, confirm_store: ConfirmStore
) -> None:
    """Classifier mode keeps its own validation (1-30) and denial code."""
    monkeypatch.setattr(docker_adapter, "_docker_client", _real_validators_client)
    result = await docker_adapter.docker_exec(
        "web",
        mode="classifier",
        prompt="ok",
        candidate_sha="0" * 40,
        timeout=31,
    )
    assert result["ok"] is False
    assert result["error"]["code"] == "CLASSIFIER_INPUT_DENIED"
    assert not confirm_store._actions


# ── docker_run ────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_timeout", [True, "60", 60.5, None, 0, -1, 601])
async def test_docker_run_timeout_invalid_before_policy_and_client(bad_timeout: object) -> None:
    with (
        patch.object(
            docker_adapter,
            "_docker_run_image_policy",
            side_effect=AssertionError("image policy read"),
        ),
        patch.object(
            docker_adapter,
            "_docker_client",
            side_effect=AssertionError("network client constructed"),
        ),
    ):
        result = await docker_adapter.docker_run("alpine:3.20", ["echo", "ok"], timeout=bad_timeout)
    _assert_invalid(result, "timeout")


@pytest.mark.asyncio
async def test_docker_run_valid_timeout_creates_confirmation(
    monkeypatch: pytest.MonkeyPatch, confirm_store: ConfirmStore
) -> None:
    monkeypatch.setenv("MCP_DOCKER_RUN_ALLOWED_IMAGES", "alpine:3.20")
    monkeypatch.setenv("MCP_DOCKER_RUN_ISOLATED_IMAGES", "")
    monkeypatch.setattr(docker_adapter, "_docker_client", _real_validators_client)
    result = await docker_adapter.docker_run("alpine:3.20", ["echo", "ok"], timeout=60)
    assert result["ok"] is True, result
    action = confirm_store._actions[result["result"]["action_id"]]
    assert action.kwargs["timeout"] == 60


# ── postgres ──────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_schema", [None, 123, "", "x" * 64, "a\x00b", True])
async def test_postgres_list_tables_schema_invalid_before_client(bad_schema: object) -> None:
    with patch.object(
        postgres_adapter, "_get_pg_client", side_effect=AssertionError("pg client constructed")
    ):
        result = await postgres_adapter.postgres_list_tables(schema=bad_schema)
    _assert_invalid(result, "schema")


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_table", [None, 123, "", "x" * 64, "a\x00b", True])
async def test_postgres_describe_table_name_invalid_before_client(bad_table: object) -> None:
    with patch.object(
        postgres_adapter, "_get_pg_client", side_effect=AssertionError("pg client constructed")
    ):
        result = await postgres_adapter.postgres_describe_table(bad_table)
    _assert_invalid(result, "table_name")


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_schema", [None, 123, "", "x" * 64, "a\x00b"])
async def test_postgres_describe_table_schema_invalid_before_client(bad_schema: object) -> None:
    with patch.object(
        postgres_adapter, "_get_pg_client", side_effect=AssertionError("pg client constructed")
    ):
        result = await postgres_adapter.postgres_describe_table("users", schema=bad_schema)
    _assert_invalid(result, "schema")


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_sql", [None, 123, "", "x" * 8193, True])
async def test_postgres_select_sql_invalid_before_client(bad_sql: object) -> None:
    with patch.object(
        postgres_adapter, "_get_pg_client", side_effect=AssertionError("pg client constructed")
    ):
        result = await postgres_adapter.postgres_select(bad_sql)
    _assert_invalid(result, "sql")


@pytest.mark.asyncio
async def test_postgres_valid_inputs_reach_client(monkeypatch: pytest.MonkeyPatch) -> None:
    client = MagicMock()
    client.list_tables = AsyncMock(return_value=[{"table_name": "users"}])
    client.describe_table = AsyncMock(return_value=[{"column_name": "id"}])
    client.execute = AsyncMock(return_value=[{"n": 1}])
    monkeypatch.setattr(postgres_adapter, "_get_pg_client", lambda: client)
    assert (await postgres_adapter.postgres_list_tables(schema="public"))["ok"] is True
    assert (await postgres_adapter.postgres_describe_table("users"))["ok"] is True
    assert (await postgres_adapter.postgres_select("SELECT 1"))["ok"] is True
    client.list_tables.assert_awaited_once_with(schema="public")
    client.describe_table.assert_awaited_once_with(schema="public", table_name="users")
    client.execute.assert_awaited_once_with("SELECT 1")


@pytest.mark.asyncio
async def test_postgres_valid_input_preserves_not_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(postgres_adapter, "_get_pg_client", lambda: None)
    for call in (
        lambda: postgres_adapter.postgres_list_tables(schema="public"),
        lambda: postgres_adapter.postgres_describe_table("users"),
        lambda: postgres_adapter.postgres_select("SELECT 1"),
    ):
        result = await call()
        assert result["ok"] is False
        assert result["error"]["code"] == "DEPENDENCY_MISSING"


# ── context7 ──────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["query", "libraryName"])
@pytest.mark.parametrize("bad_value", [None, 123, "", "   ", "x" * 513, True])
async def test_resolve_library_id_invalid_before_upstream(field: str, bad_value: object) -> None:
    kwargs = {"query": "react", "libraryName": "React"}
    kwargs[field] = bad_value
    with patch.object(
        context7_adapter,
        "_call_context7_upstream",
        side_effect=AssertionError("upstream called"),
    ):
        result = await context7_adapter.resolve_library_id(**kwargs)
    _assert_invalid(result, field)


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["libraryId", "query"])
@pytest.mark.parametrize("bad_value", [None, 123, "", "   ", "x" * 513, True])
async def test_query_docs_invalid_before_upstream(field: str, bad_value: object) -> None:
    kwargs = {"libraryId": "/vercel/next.js", "query": "routing"}
    kwargs[field] = bad_value
    with patch.object(
        context7_adapter,
        "_call_context7_upstream",
        side_effect=AssertionError("upstream called"),
    ):
        result = await context7_adapter.query_docs(**kwargs)
    _assert_invalid(result, field)


@pytest.mark.asyncio
async def test_context7_valid_inputs_reach_upstream(monkeypatch: pytest.MonkeyPatch) -> None:
    upstream = AsyncMock(return_value="lib-id-42")
    monkeypatch.setattr(context7_adapter, "_call_context7_upstream", upstream)
    assert (await context7_adapter.resolve_library_id("react", "React"))["ok"] is True
    assert (await context7_adapter.query_docs("/vercel/next.js", "routing"))["ok"] is True
    upstream.assert_awaited()


@pytest.mark.asyncio
async def test_context7_upstream_failure_preserved_on_valid_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        context7_adapter,
        "_call_context7_upstream",
        AsyncMock(side_effect=RuntimeError("upstream down")),
    )
    result = await context7_adapter.query_docs("/vercel/next.js", "routing")
    assert result["ok"] is False
    assert result["error"]["code"] == "REMOTE_API_ERROR"


# ── coordination: coord_inbox / coord_board project type ──────────


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["coord_inbox", "coord_board"])
@pytest.mark.parametrize("bad_project", [None, 123, "", ["agent-ssh-gateway"], 1.5, True])
async def test_coord_readers_project_invalid_before_registry(
    tool_name: str, bad_project: object
) -> None:
    with (
        patch.object(
            coordination_adapter, "_registered", side_effect=AssertionError("registry lookup")
        ),
        patch.object(
            coordination_adapter,
            "_connection",
            side_effect=AssertionError("connection built"),
        ),
    ):
        result = await getattr(coordination_adapter, tool_name)(bad_project)
    _assert_invalid(result, "project")


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["coord_inbox", "coord_board"])
async def test_coord_readers_valid_project_reaches_connection(
    monkeypatch: pytest.MonkeyPatch, tool_name: str
) -> None:
    monkeypatch.setattr(
        coordination_adapter,
        "_connection",
        AsyncMock(side_effect=RuntimeError("GITEA_TOKEN is not configured")),
    )
    result = await getattr(coordination_adapter, tool_name)("agent-ssh-gateway")
    assert result["ok"] is False
    assert result["error"]["code"] == "DEPENDENCY_MISSING"


# ── coordination pre-validation (#1312): coord_inbox / coord_board ─
#
# The two tests above already cover a non-string project. The block below
# covers the remaining pre-validation added in c3e7a3a9: registered-name
# shape, include_summary/limit/offset ranges, and the same checks on the
# other coordination surfaces and on workflow dispatch. Every invalid case
# patches _registered/_connection/server_attr (coordination) or _context
# (workflow dispatch) with AssertionError sentinels, so a regression that
# validates after registry/token/client access fails loudly instead of
# silently returning INVALID_INPUT from the next layer.


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["coord_inbox", "coord_board"])
@pytest.mark.parametrize(
    "bad_project", ["", "   ", "bad project", "bad/project", "-leading", "x" * 101, 123, None]
)
async def test_coord_readers_bad_project_shape_before_registry(
    tool_name: str, bad_project: object
) -> None:
    with (
        patch.object(
            coordination_adapter, "_registered", side_effect=AssertionError("registry lookup")
        ),
        patch.object(
            coordination_adapter,
            "_connection",
            side_effect=AssertionError("connection built"),
        ),
    ):
        result = await getattr(coordination_adapter, tool_name)(bad_project)  # type: ignore[arg-type]
    _assert_invalid(result, "project")


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["coord_inbox", "coord_board"])
@pytest.mark.parametrize("bad_summary", [1, 0, "yes", None, 1.0])
async def test_coord_readers_include_summary_must_be_bool_before_connection(
    tool_name: str, bad_summary: object
) -> None:
    with patch.object(
        coordination_adapter,
        "_connection",
        side_effect=AssertionError("connection built"),
    ):
        result = await getattr(coordination_adapter, tool_name)(
            "agent-ssh-gateway", include_summary=bad_summary  # type: ignore[arg-type]
        )
    _assert_invalid(result, "include_summary")


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["coord_inbox", "coord_board"])
@pytest.mark.parametrize("bad_limit", [True, False, "10", 2.5, None, 0, -1, 31, 501])
async def test_coord_readers_limit_range_before_connection(
    tool_name: str, bad_limit: object
) -> None:
    with patch.object(
        coordination_adapter,
        "_connection",
        side_effect=AssertionError("connection built"),
    ):
        result = await getattr(coordination_adapter, tool_name)(
            "agent-ssh-gateway", limit=bad_limit  # type: ignore[arg-type]
        )
    _assert_invalid(result, "limit")
    assert result["error"]["details"]["min_value"] == 1
    assert result["error"]["details"]["max_value"] == 30


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["coord_inbox", "coord_board"])
@pytest.mark.parametrize("bad_offset", [True, "0", 1.5, None, -1, 500, 1000])
async def test_coord_readers_offset_range_before_connection(
    tool_name: str, bad_offset: object
) -> None:
    with patch.object(
        coordination_adapter,
        "_connection",
        side_effect=AssertionError("connection built"),
    ):
        result = await getattr(coordination_adapter, tool_name)(
            "agent-ssh-gateway", offset=bad_offset  # type: ignore[arg-type]
        )
    _assert_invalid(result, "offset")
    assert result["error"]["details"]["min_value"] == 0
    assert result["error"]["details"]["max_value"] == 499


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["coord_inbox", "coord_board"])
async def test_coord_readers_boundary_limit_offset_reach_connection(
    monkeypatch: pytest.MonkeyPatch, tool_name: str
) -> None:
    connection = AsyncMock(side_effect=RuntimeError("GITEA_TOKEN is not configured"))
    monkeypatch.setattr(coordination_adapter, "_connection", connection)
    for kwargs in ({"limit": 1}, {"limit": 30}, {"offset": 0}, {"offset": 499}):
        result = await getattr(coordination_adapter, tool_name)("agent-ssh-gateway", **kwargs)
        assert result["ok"] is False, result
        assert result["error"]["code"] == "DEPENDENCY_MISSING", result
    assert connection.await_count == 4


# ── coordination pre-validation: coord_open ────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_issue", [None, True, "1", 1.5, 0, -3, -1]
)
async def test_coord_open_issue_number_before_connection(bad_issue: object) -> None:
    with patch.object(
        coordination_adapter,
        "_connection",
        side_effect=AssertionError("connection built"),
    ):
        result = await coordination_adapter.coord_open(
            "agent-ssh-gateway", bad_issue  # type: ignore[arg-type]
        )
    _assert_invalid(result, "issue_number")
    assert result["error"]["details"]["min_value"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_cursor",
    [
        123,
        True,
        "",
        "review:bad",
        "review:" + "z" * 64 + ":1:1:" + "a" * 64,
        "a" * 63 + ":1:1",
        "a" * 64 + ":1",
        "A" * 64 + ":1:1",
    ],
)
async def test_coord_open_bad_history_cursor_before_connection(bad_cursor: object) -> None:
    with patch.object(
        coordination_adapter,
        "_connection",
        side_effect=AssertionError("connection built"),
    ):
        result = await coordination_adapter.coord_open(
            "agent-ssh-gateway", 1, history_cursor=bad_cursor  # type: ignore[arg-type]
        )
    _assert_invalid(result, "history_cursor")


@pytest.mark.asyncio
async def test_coord_open_valid_history_cursors_reach_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        coordination_adapter,
        "_connection",
        AsyncMock(side_effect=RuntimeError("GITEA_TOKEN is not configured")),
    )
    for cursor in (
        None,
        "review",
        "a" * 64 + ":1:1",
        "review:" + "a" * 64 + ":12:1234567890:" + "b" * 64,
    ):
        result = await coordination_adapter.coord_open(
            "agent-ssh-gateway", 1, history_cursor=cursor
        )
        assert result["ok"] is False, result
        assert result["error"]["code"] == "DEPENDENCY_MISSING", result


# ── coordination pre-validation: coord_create ──────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,bad_value",
    [
        ("source_project", "bad project"),
        ("source_project", ""),
        ("target_project", "bad/project"),
        ("target_project", None),
        ("title", ""),
        ("title", "   "),
        ("title", "x" * 161),
        ("title", 123),
        ("title", "a" + chr(0) + "b"),
        ("message", ""),
        ("message", "x" * 6001),
        ("message", None),
        ("request_key", "short"),
        ("request_key", "UPPERCASE-KEY"),
        ("request_key", "-leading-key"),
        ("request_key", 123),
    ],
)
async def test_coord_create_invalid_before_registry(
    field: str, bad_value: object
) -> None:
    kwargs: dict[str, object] = {
        "source_project": "agent-ssh-gateway",
        "target_project": "agent-ssh-gateway",
        "title": "Valid title",
        "message": "Valid message",
        "request_key": "valid-key-1",
    }
    kwargs[field] = bad_value
    with (
        patch.object(
            coordination_adapter, "_registered", side_effect=AssertionError("registry lookup")
        ),
        patch.object(
            coordination_adapter,
            "_connection",
            side_effect=AssertionError("connection built"),
        ),
    ):
        result = await coordination_adapter.coord_create(**kwargs)  # type: ignore[arg-type]
    _assert_invalid(result, field)


@pytest.mark.asyncio
async def test_coord_create_valid_inputs_reach_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        coordination_adapter,
        "_registered",
        lambda project: (_ for _ in ()).throw(RuntimeError("registry reached")),
    )
    result = await coordination_adapter.coord_create(
        "agent-ssh-gateway", "agent-ssh-gateway", "t" * 160, "m" * 6000, "valid-key-1"
    )
    assert result["ok"] is False, result
    assert result["error"]["code"] != "INVALID_INPUT", result


# ── coordination pre-validation: _mutate via reply/accept/update ──


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["coord_reply", "coord_accept"])
@pytest.mark.parametrize(
    "bad_issue", [None, True, "1", 0, -2]
)
async def test_coord_mutate_issue_number_before_connection(
    tool_name: str, bad_issue: object
) -> None:
    with patch.object(
        coordination_adapter,
        "_connection",
        side_effect=AssertionError("connection built"),
    ):
        result = await getattr(coordination_adapter, tool_name)(
            "agent-ssh-gateway", bad_issue, "Valid message", "valid-key-1"  # type: ignore[arg-type]
        )
    _assert_invalid(result, "issue_number")


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["coord_reply", "coord_accept"])
@pytest.mark.parametrize("bad_message", ["", "   ", "x" * 6001, None, 123])
async def test_coord_mutate_message_before_connection(
    tool_name: str, bad_message: object
) -> None:
    with patch.object(
        coordination_adapter,
        "_connection",
        side_effect=AssertionError("connection built"),
    ):
        result = await getattr(coordination_adapter, tool_name)(
            "agent-ssh-gateway", 1, bad_message, "valid-key-1"  # type: ignore[arg-type]
        )
    _assert_invalid(result, "message")


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["coord_reply", "coord_accept"])
@pytest.mark.parametrize("bad_key", ["short", "UPPERCASE-KEY", "-leading-key", None, 123])
async def test_coord_mutate_request_key_before_connection(
    tool_name: str, bad_key: object
) -> None:
    with patch.object(
        coordination_adapter,
        "_connection",
        side_effect=AssertionError("connection built"),
    ):
        result = await getattr(coordination_adapter, tool_name)(
            "agent-ssh-gateway", 1, "Valid message", bad_key  # type: ignore[arg-type]
        )
    _assert_invalid(result, "request_key")


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_state", ["message", "closed", "", None, 123])
async def test_coord_update_bad_state_before_connection(bad_state: object) -> None:
    with patch.object(
        coordination_adapter,
        "_connection",
        side_effect=AssertionError("connection built"),
    ):
        result = await coordination_adapter.coord_update(
            "agent-ssh-gateway", 1, bad_state, "Valid message", "valid-key-1"  # type: ignore[arg-type]
        )
    _assert_invalid(result, "state")
    assert result["error"]["details"]["allowed_values"] == [
        "accepted",
        "waiting_review",
        "resolved",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["accepted", "waiting_review", "resolved"])
async def test_coord_update_valid_state_reaches_connection(
    monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    monkeypatch.setattr(
        coordination_adapter,
        "_connection",
        AsyncMock(side_effect=RuntimeError("GITEA_TOKEN is not configured")),
    )
    result = await coordination_adapter.coord_update(
        "agent-ssh-gateway", 1, state, "Valid message", "valid-key-1"
    )
    assert result["ok"] is False, result
    assert result["error"]["code"] == "DEPENDENCY_MISSING", result


@pytest.mark.asyncio
async def test_coord_reply_valid_inputs_reach_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        coordination_adapter,
        "_connection",
        AsyncMock(side_effect=RuntimeError("GITEA_TOKEN is not configured")),
    )
    result = await coordination_adapter.coord_reply(
        "agent-ssh-gateway", 1, "m" * 6000, "valid-key-1"
    )
    assert result["ok"] is False, result
    assert result["error"]["code"] == "DEPENDENCY_MISSING", result


# ── coordination pre-validation: coord_close ───────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,bad_value",
    [
        ("project", "bad project"),
        ("project", ""),
        ("issue_number", 0),
        ("issue_number", True),
        ("issue_number", "1"),
        ("resolution_event_id", 0),
        ("resolution_event_id", -1),
        ("resolution_event_id", True),
        ("resolution_event_id", "1"),
        ("expected_state_sha256", "a" * 63),
        ("expected_state_sha256", "A" * 64),
        ("expected_state_sha256", "z" * 64),
        ("expected_state_sha256", None),
        ("request_key", "short"),
        ("request_key", "UPPERCASE-KEY"),
        ("reason", ""),
        ("reason", "x" * 501),
        ("reason", None),
    ],
)
async def test_coord_close_invalid_before_connection(field: str, bad_value: object) -> None:
    kwargs: dict[str, object] = {
        "project": "agent-ssh-gateway",
        "issue_number": 1,
        "resolution_event_id": 1,
        "expected_state_sha256": "a" * 64,
        "request_key": "valid-key-1",
        "reason": "Verified resolution",
    }
    kwargs[field] = bad_value
    with patch.object(
        coordination_adapter,
        "_connection",
        side_effect=AssertionError("connection built"),
    ):
        result = await coordination_adapter.coord_close(**kwargs)  # type: ignore[arg-type]
    _assert_invalid(result, field)


@pytest.mark.asyncio
async def test_coord_close_valid_inputs_reach_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        coordination_adapter,
        "_connection",
        AsyncMock(side_effect=RuntimeError("GITEA_TOKEN is not configured")),
    )
    result = await coordination_adapter.coord_close(
        "agent-ssh-gateway",
        1,
        1,
        "a" * 64,
        "valid-key-1",
        "x" * 500,
    )
    assert result["ok"] is False, result
    assert result["error"]["code"] != "INVALID_INPUT", result


# ── workflow dispatch pre-validation: gitea_dispatch_workflow ─────


def _dispatch_arguments(**changes: object) -> dict[str, object]:
    args: dict[str, object] = {
        "owner": "gpakoh",
        "repo": "project",
        "workflow_path": ".github/workflows/probe.yml",
        "ref": "refs/heads/master",
        "expected_ref_sha": "a" * 40,
        "inputs": {"approved": True},
        "operation_key": "qualified-mcp-probe-v1",
        "reason": "Operator explicitly requests this harmless probe",
    }
    args.update(changes)
    return args


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,bad_value",
    [
        ("owner", ""),
        ("owner", "bad owner"),
        ("owner", "-leading"),
        ("owner", 123),
        ("repo", ""),
        ("repo", "bad/repo"),
        ("repo", None),
        ("workflow_path", "workflows/probe.yml"),
        ("workflow_path", ".github/workflows/probe.txt"),
        ("workflow_path", ".github/workflows/../probe.yml"),
        ("workflow_path", ".github/workflows/.yml"),
        ("workflow_path", ".github/workflows/sub/probe.yml"),
        ("workflow_path", None),
        ("ref", "master"),
        ("ref", "refs/tags/v1"),
        ("ref", "refs/heads/"),
        ("ref", "refs/heads/-bad"),
        ("ref", "refs/heads/bad..branch"),
        ("ref", "refs/heads/bad//branch"),
        ("ref", "refs/heads/bad."),
        ("ref", "refs/heads/bad.lock"),
        ("ref", None),
        ("expected_ref_sha", "a" * 39),
        ("expected_ref_sha", "A" * 40),
        ("expected_ref_sha", "z" * 40),
        ("expected_ref_sha", None),
        ("operation_key", "short"),
        ("operation_key", "-leading-key"),
        ("operation_key", "k" * 129),
        ("operation_key", None),
        ("inputs", None),
        ("inputs", []),
        ("inputs", {"nested": {"x": 1}}),
        ("inputs", {"list": ["x"]}),
        ("inputs", {"none": None}),
        ("inputs", {"nan": float("nan")}),
        ("inputs", {"inf": float("inf")}),
        ("inputs", {"": "empty-name"}),
        ("inputs", {f"k{i}": 1 for i in range(26)}),
        ("reason", "too short"),
        ("reason", "x" * 501),
        ("reason", None),
        ("dry_run", 1),
        ("dry_run", "yes"),
        ("dry_run", None),
    ],
)
async def test_gitea_dispatch_workflow_invalid_before_context(
    field: str, bad_value: object
) -> None:
    with patch.object(
        workflow_dispatch_adapter,
        "_context",
        side_effect=AssertionError("context built"),
    ):
        result = await workflow_dispatch_adapter.gitea_dispatch_workflow(
            **_dispatch_arguments(**{field: bad_value})  # type: ignore[arg-type]
        )
    _assert_invalid(result, field)


@pytest.mark.asyncio
async def test_gitea_dispatch_workflow_valid_inputs_reach_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        workflow_dispatch_adapter,
        "_context",
        lambda owner, repo: (_ for _ in ()).throw(RuntimeError("context reached")),
    )
    result = await workflow_dispatch_adapter.gitea_dispatch_workflow(
        **_dispatch_arguments(inputs={"s": "x", "i": 1, "f": 1.5, "b": False}, dry_run=True)
    )
    assert result["ok"] is False, result
    assert result["error"]["code"] != "INVALID_INPUT", result


@pytest.mark.asyncio
async def test_gitea_dispatch_workflow_reason_boundary_reaches_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        workflow_dispatch_adapter,
        "_context",
        lambda owner, repo: (_ for _ in ()).throw(RuntimeError("context reached")),
    )
    result = await workflow_dispatch_adapter.gitea_dispatch_workflow(
        **_dispatch_arguments(reason="x" * 20)
    )
    assert result["ok"] is False, result
    assert result["error"]["code"] != "INVALID_INPUT", result


# ── workflow dispatch pre-validation: gitea_workflow_dispatch_status ──


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,bad_value",
    [
        ("owner", ""),
        ("owner", "bad owner"),
        ("owner", 123),
        ("repo", ""),
        ("repo", "bad/repo"),
        ("repo", None),
        ("operation_key", "short"),
        ("operation_key", "-leading-key"),
        ("operation_key", "k" * 129),
        ("operation_key", None),
    ],
)
async def test_gitea_workflow_dispatch_status_invalid_before_context(
    field: str, bad_value: object
) -> None:
    args = {"owner": "gpakoh", "repo": "project", "operation_key": "qualified-mcp-probe-v1"}
    args[field] = bad_value
    with patch.object(
        workflow_dispatch_adapter,
        "_context",
        side_effect=AssertionError("context built"),
    ):
        result = await workflow_dispatch_adapter.gitea_workflow_dispatch_status(**args)  # type: ignore[arg-type]
    _assert_invalid(result, field)


@pytest.mark.asyncio
async def test_gitea_workflow_dispatch_status_valid_reaches_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        workflow_dispatch_adapter,
        "_context",
        lambda owner, repo: (_ for _ in ()).throw(RuntimeError("context reached")),
    )
    result = await workflow_dispatch_adapter.gitea_workflow_dispatch_status(
        "gpakoh", "project", "qualified-mcp-probe-v1"
    )
    assert result["ok"] is False, result
    assert result["error"]["code"] != "INVALID_INPUT", result
