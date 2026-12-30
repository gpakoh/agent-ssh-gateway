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
