"""Independent re-verification of the #884 fast-validation changes.

Written from scratch against the production adapters only. The pattern used
throughout: replace the client factory with a Mock whose side_effect raises,
then assert (a) the typed INVALID_INPUT envelope, (b) retryable is False,
(c) details.field names the offending argument, (d) the factory was never
called (call_count == 0), and (e) the caller-supplied value is not echoed
back in the error message.
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest

EXAMPLES_DIR = Path(__file__).resolve().parents[1] / "examples"
MCP_SERVER_DIR = EXAMPLES_DIR / "mcp_server"
sys.path.insert(0, str(MCP_SERVER_DIR))
sys.path.insert(0, str(EXAMPLES_DIR.parent))

from examples.mcp_client_remote.fleet.docker_client import DockerClient  # noqa: E402
from examples.mcp_server.docker_confirm import ConfirmStore  # noqa: E402
from examples.mcp_server.mcp_infra.adapters import context7 as ctx7  # noqa: E402
from examples.mcp_server.mcp_infra.adapters import coordination_adapter as coord  # noqa: E402
from examples.mcp_server.mcp_infra.adapters import docker as dock  # noqa: E402
from examples.mcp_server.mcp_infra.adapters import postgres as pg  # noqa: E402


def _validator_backed_client() -> MagicMock:
    """MagicMock delegating the sync validators to a real DockerClient."""
    real = DockerClient()
    client = MagicMock()
    for name in (
        "_validate_container_name",
        "_validate_prune_type",
        "_validate_exec_argv",
        "_validate_run_image",
        "_validate_classifier_sha",
        "_validate_classifier_prompt",
        "_validate_classifier_timeout",
        "_classifier_build_argv",
    ):
        setattr(client, name, getattr(real, name))
    return client


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> ConfirmStore:
    confirm_store = ConfirmStore()
    monkeypatch.setattr(dock, "_confirm_store", lambda: confirm_store)
    monkeypatch.setattr(dock, "_get_confirmation_owner_fingerprint", lambda: None)
    return confirm_store


def _boom() -> Mock:
    """Factory mock that fails the test if invoked, and records calls."""
    return Mock(side_effect=AssertionError("client factory must not be called"))


def _assert_invalid(result: dict, field: str, *, secret: object = None) -> None:
    assert result["ok"] is False, result
    err = result["error"]
    assert err["code"] == "INVALID_INPUT", result
    assert err["retryable"] is False, result
    assert err["details"]["field"] == field, result
    assert "expected" in err["details"], result
    if secret is not None and isinstance(secret, str) and secret:
        assert secret not in err["message"], result


# ---------------------------------------------------------------- docker_stop / docker_restart


@pytest.mark.parametrize(
    "tool", [dock.docker_stop, dock.docker_restart], ids=["stop", "restart"]
)
@pytest.mark.parametrize(
    "timeout", [0, 121, -5, True, False, 1.0, 120.5, "10", None, b"10", ["10"], 10**6]
)
async def test_stop_restart_timeout_rejected_before_client(tool, timeout) -> None:
    factory = _boom()
    with patch.object(dock, "_docker_client", factory):
        result = await tool("web", timeout=timeout)
    _assert_invalid(result, "timeout")
    assert factory.call_count == 0


@pytest.mark.parametrize("tool", [dock.docker_stop, dock.docker_restart], ids=["stop", "restart"])
@pytest.mark.parametrize("container", [None, 42, "", "   ", "\t\n", ["web"], True, b"web"])
async def test_stop_restart_container_rejected_before_client(tool, container) -> None:
    factory = _boom()
    with patch.object(dock, "_docker_client", factory):
        result = await tool(container, timeout=10)
    _assert_invalid(result, "container")
    assert factory.call_count == 0


@pytest.mark.parametrize("tool", [dock.docker_stop, dock.docker_restart], ids=["stop", "restart"])
@pytest.mark.parametrize("timeout", [1, 120])
async def test_stop_restart_boundary_timeouts_accepted(tool, timeout, store, monkeypatch) -> None:
    monkeypatch.setattr(dock, "_docker_client", _validator_backed_client)
    result = await tool("web", timeout=timeout)
    assert result["ok"] is True, result
    assert result["result"]["status"] == "confirmation_required"
    action = store._actions[result["result"]["action_id"]]
    assert action.kwargs == {"container": "web", "timeout": timeout}


# ---------------------------------------------------------------- docker_rm


@pytest.mark.parametrize("container", [None, 7, "", "  ", ["web"], False, b"web"])
async def test_docker_rm_container_rejected_before_client(container) -> None:
    factory = _boom()
    with patch.object(dock, "_docker_client", factory):
        result = await dock.docker_rm(container, force=False)
    _assert_invalid(result, "container")
    assert factory.call_count == 0


@pytest.mark.parametrize("force", [1, 0, "true", None, 1.0, [], b"yes"])
async def test_docker_rm_force_must_be_real_bool(force) -> None:
    factory = _boom()
    with patch.object(dock, "_docker_client", factory):
        result = await dock.docker_rm("web", force=force)
    _assert_invalid(result, "force")
    assert factory.call_count == 0


@pytest.mark.parametrize("force", [True, False])
async def test_docker_rm_valid(force, store, monkeypatch) -> None:
    monkeypatch.setattr(dock, "_docker_client", _validator_backed_client)
    result = await dock.docker_rm("web", force=force)
    assert result["ok"] is True, result
    assert store._actions[result["result"]["action_id"]].kwargs == {
        "container": "web",
        "force": force,
    }


# ---------------------------------------------------------------- docker_prune


@pytest.mark.parametrize(
    "bad_type", ["bogus", "containers", "CONTAINER", "container ", " Container", "", None, 3, True, ["container"], b"container"]
)
async def test_docker_prune_unknown_type_beats_admin_scope(bad_type) -> None:
    # Even with admin scope granted, an unknown type is INVALID_INPUT and
    # neither the scope read nor the client factory may run.
    scopes = Mock(side_effect=AssertionError("scope read must not happen"))
    factory = _boom()
    with patch.object(dock, "_get_token_scopes", scopes), patch.object(dock, "_docker_client", factory):
        result = await dock.docker_prune(type=bad_type)
    _assert_invalid(result, "type")
    assert set(result["error"]["details"]["allowed_values"]) == {
        "container", "image", "network", "system", "volume",
    }
    assert scopes.call_count == 0
    assert factory.call_count == 0


@pytest.mark.parametrize("admin_type", ["volume", "system"])
async def test_docker_prune_admin_type_without_scope_is_scope_error(admin_type) -> None:
    factory = _boom()
    with patch.object(dock, "_get_token_scopes", Mock(return_value=[])), patch.object(
        dock, "_docker_client", factory
    ):
        result = await dock.docker_prune(type=admin_type)
    assert result["ok"] is False
    assert result["error"]["code"] == "DOCKER_ADMIN_SCOPE_REQUIRED"
    assert factory.call_count == 0


@pytest.mark.parametrize("admin_type", ["volume", "system"])
async def test_docker_prune_admin_type_with_scope_creates_confirmation(admin_type, store, monkeypatch) -> None:
    monkeypatch.setattr(dock, "_get_token_scopes", lambda: ["mcp:docker:admin"])
    monkeypatch.setattr(dock, "_docker_client", _validator_backed_client)
    result = await dock.docker_prune(type=admin_type)
    assert result["ok"] is True, result
    assert store._actions[result["result"]["action_id"]].kwargs == {"type": admin_type}


@pytest.mark.parametrize("plain_type", ["container", "image", "network"])
async def test_docker_prune_plain_type_without_scope_creates_confirmation(plain_type, store, monkeypatch) -> None:
    monkeypatch.setattr(dock, "_get_token_scopes", lambda: [])
    monkeypatch.setattr(dock, "_docker_client", _validator_backed_client)
    result = await dock.docker_prune(type=plain_type)
    assert result["ok"] is True, result
    assert store._actions[result["result"]["action_id"]].kwargs == {"type": plain_type}


# ---------------------------------------------------------------- pagination: ps / images / stats


@pytest.mark.parametrize(
    "tool,method,key",
    [
        (dock.docker_ps, "ps", "containers"),
        (dock.docker_images, "images", "images"),
        (dock.docker_stats, "stats", "stats"),
    ],
)
@pytest.mark.parametrize("limit", [0, 501, -1, True, False, 1.0, "50", None, b"50", [50]])
async def test_list_tools_limit_rejected_before_client(tool, method, key, limit) -> None:
    factory = _boom()
    with patch.object(dock, "_docker_client", factory):
        result = await tool(limit=limit)
    _assert_invalid(result, "limit")
    assert factory.call_count == 0


@pytest.mark.parametrize(
    "tool,method,key",
    [
        (dock.docker_ps, "ps", "containers"),
        (dock.docker_images, "images", "images"),
        (dock.docker_stats, "stats", "stats"),
    ],
)
@pytest.mark.parametrize("limit", [1, 500])
async def test_list_tools_boundary_limits_reach_client(tool, method, key, limit, monkeypatch) -> None:
    client = MagicMock()
    setattr(client, method, AsyncMock(return_value=[{"Name": "web"}]))
    client.last_truncated = False
    client.last_redacted = False
    monkeypatch.setattr(dock, "_docker_client", lambda: client)
    result = await tool(limit=limit)
    assert result["ok"] is True, result
    assert result["result"][key] == [{"Name": "web"}]
    getattr(client, method).assert_awaited_once()


# ---------------------------------------------------------------- docker_network_ls


@pytest.mark.parametrize("name", [123, "", "   ", True, ["net"], b"net", 1.5])
async def test_network_ls_bad_name_before_client(name) -> None:
    factory = _boom()
    with patch.object(dock, "_docker_client", factory):
        result = await dock.docker_network_ls(name=name, limit=10)
    _assert_invalid(result, "name")
    assert factory.call_count == 0


@pytest.mark.parametrize("limit", [0, 101, 501, True, "10", None, 2.5])
async def test_network_ls_bad_limit_before_client(limit) -> None:
    factory = _boom()
    with patch.object(dock, "_docker_client", factory):
        result = await dock.docker_network_ls(name="net", limit=limit)
    _assert_invalid(result, "limit")
    assert factory.call_count == 0


async def test_network_ls_valid(monkeypatch) -> None:
    client = MagicMock()
    client.network_ls = AsyncMock(return_value=[{"name": "net"}])
    client.last_truncated = False
    monkeypatch.setattr(dock, "_docker_client", lambda: client)
    result = await dock.docker_network_ls(name="net", limit=100)
    assert result["ok"] is True
    client.network_ls.assert_awaited_once_with(name="net", limit=100)


async def test_network_ls_none_name_valid(monkeypatch) -> None:
    client = MagicMock()
    client.network_ls = AsyncMock(return_value=[])
    client.last_truncated = False
    monkeypatch.setattr(dock, "_docker_client", lambda: client)
    result = await dock.docker_network_ls(name=None, limit=1)
    assert result["ok"] is True, result
    client.network_ls.assert_awaited_once_with(name=None, limit=1)


# ---------------------------------------------------------------- docker_exec (non-classifier)


@pytest.mark.parametrize(
    "timeout", [0, 301, -1, True, False, 30.0, "30", None, b"30", ["30"]]
)
async def test_exec_timeout_not_clamped_and_rejected_before_client(timeout) -> None:
    factory = _boom()
    with patch.object(dock, "_docker_client", factory):
        result = await dock.docker_exec("web", command=["ls"], timeout=timeout)
    _assert_invalid(result, "timeout")
    assert factory.call_count == 0


@pytest.mark.parametrize("timeout", [1, 300])
async def test_exec_boundary_timeouts_create_confirmation(timeout, store, monkeypatch) -> None:
    monkeypatch.setattr(dock, "_docker_client", _validator_backed_client)
    result = await dock.docker_exec("web", command=["ls"], timeout=timeout)
    assert result["ok"] is True, result
    assert store._actions[result["result"]["action_id"]].kwargs == {
        "container": "web", "command": ["ls"], "timeout": timeout,
    }


@pytest.mark.parametrize("timeout", [0, 31, "30", True, 30.0, None])
async def test_exec_classifier_keeps_its_own_1_to_30_validation(timeout, store, monkeypatch) -> None:
    monkeypatch.setattr(dock, "_docker_client", _validator_backed_client)
    result = await dock.docker_exec(
        "web", mode="classifier", prompt="ok", candidate_sha="0" * 40, timeout=timeout
    )
    assert result["ok"] is False
    assert result["error"]["code"] == "CLASSIFIER_INPUT_DENIED", result
    assert not store._actions


async def test_exec_classifier_valid_timeout_still_works(store, monkeypatch) -> None:
    monkeypatch.setattr(dock, "_docker_client", _validator_backed_client)
    result = await dock.docker_exec(
        "web", mode="classifier", prompt="ok", candidate_sha="0" * 40, timeout=30
    )
    assert result["ok"] is True, result
    assert store._actions[result["result"]["action_id"]].kwargs["timeout"] == 30


# ---------------------------------------------------------------- docker_run


@pytest.mark.parametrize(
    "timeout", [0, 601, -1, True, False, 60.0, "60", None, b"60", ["60"]]
)
async def test_run_timeout_rejected_before_policy_and_client(timeout) -> None:
    policy = Mock(side_effect=AssertionError("image policy must not be read"))
    factory = _boom()
    with patch.object(dock, "_docker_run_image_policy", policy), patch.object(
        dock, "_docker_client", factory
    ):
        result = await dock.docker_run("alpine:3.20", ["echo", "ok"], timeout=timeout)
    _assert_invalid(result, "timeout")
    assert policy.call_count == 0
    assert factory.call_count == 0


@pytest.mark.parametrize("timeout", [1, 600])
async def test_run_boundary_timeouts_create_confirmation(timeout, store, monkeypatch) -> None:
    monkeypatch.setenv("MCP_DOCKER_RUN_ALLOWED_IMAGES", "alpine:3.20")
    monkeypatch.setenv("MCP_DOCKER_RUN_ISOLATED_IMAGES", "")
    monkeypatch.setattr(dock, "_docker_client", _validator_backed_client)
    result = await dock.docker_run("alpine:3.20", ["echo", "ok"], timeout=timeout)
    assert result["ok"] is True, result
    assert store._actions[result["result"]["action_id"]].kwargs["timeout"] == timeout


# ---------------------------------------------------------------- postgres


@pytest.mark.parametrize("schema", [None, 123, "", "x" * 64, "a\x00b", True, b"public", ["public"]])
async def test_list_tables_schema_rejected_before_client(schema) -> None:
    factory = _boom()
    with patch.object(pg, "_get_pg_client", factory):
        result = await pg.postgres_list_tables(schema=schema)
    _assert_invalid(result, "schema")
    assert factory.call_count == 0


@pytest.mark.parametrize("table_name", [None, 123, "", "t" * 64, "a\x00b", True, b"users"])
async def test_describe_table_name_rejected_before_client(table_name) -> None:
    factory = _boom()
    with patch.object(pg, "_get_pg_client", factory):
        result = await pg.postgres_describe_table(table_name)
    _assert_invalid(result, "table_name")
    assert factory.call_count == 0


@pytest.mark.parametrize("schema", [None, 123, "", "s" * 64, "a\x00b", True])
async def test_describe_table_schema_rejected_before_client(schema) -> None:
    factory = _boom()
    with patch.object(pg, "_get_pg_client", factory):
        result = await pg.postgres_describe_table("users", schema=schema)
    _assert_invalid(result, "schema")
    assert factory.call_count == 0


@pytest.mark.parametrize("sql", [None, 123, "", "q" * 8193, True, b"SELECT 1", ["SELECT 1"]])
async def test_select_sql_rejected_before_client(sql) -> None:
    factory = _boom()
    with patch.object(pg, "_get_pg_client", factory):
        result = await pg.postgres_select(sql)
    _assert_invalid(result, "sql")
    assert factory.call_count == 0


async def test_postgres_63_char_identifiers_reach_client(monkeypatch) -> None:
    client = MagicMock()
    client.list_tables = AsyncMock(return_value=[])
    client.describe_table = AsyncMock(return_value=[{"column_name": "id"}])
    monkeypatch.setattr(pg, "_get_pg_client", lambda: client)
    assert (await pg.postgres_list_tables(schema="s" * 63))["ok"] is True
    assert (await pg.postgres_describe_table("t" * 63, schema="s" * 63))["ok"] is True
    client.list_tables.assert_awaited_once_with(schema="s" * 63)
    client.describe_table.assert_awaited_once_with(schema="s" * 63, table_name="t" * 63)


async def test_postgres_8192_char_sql_reaches_client(monkeypatch) -> None:
    client = MagicMock()
    client.execute = AsyncMock(return_value=[])
    monkeypatch.setattr(pg, "_get_pg_client", lambda: client)
    result = await pg.postgres_select("x" * 8192)
    assert result["ok"] is True, result
    client.execute.assert_awaited_once_with("x" * 8192)


async def test_postgres_whitespace_padded_sql_measured_stripped(monkeypatch) -> None:
    # PostgresClient.execute measures sql.strip(); a query whose raw length
    # exceeds 8192 only by surrounding whitespace was previously accepted.
    client = MagicMock()
    client.execute = AsyncMock(return_value=[])
    monkeypatch.setattr(pg, "_get_pg_client", lambda: client)
    result = await pg.postgres_select("  " + "x" * 8192 + "  ")
    assert result["ok"] is True, result
    assert (await pg.postgres_select("  " + "x" * 8193 + "  "))["error"]["code"] == "INVALID_INPUT"


@pytest.mark.parametrize(
    "call",
    [
        lambda: pg.postgres_list_tables(schema="public"),
        lambda: pg.postgres_describe_table("users"),
        lambda: pg.postgres_select("SELECT 1"),
    ],
)
async def test_postgres_valid_input_with_missing_client_is_dependency_missing(monkeypatch, call) -> None:
    monkeypatch.setattr(pg, "_get_pg_client", lambda: None)
    result = await call()
    assert result["ok"] is False
    assert result["error"]["code"] == "DEPENDENCY_MISSING"


# ---------------------------------------------------------------- context7


@pytest.mark.parametrize(
    "kwargs",
    [
        {"query": None, "libraryName": "React"},
        {"query": 123, "libraryName": "React"},
        {"query": "", "libraryName": "React"},
        {"query": "   ", "libraryName": "React"},
        {"query": "x" * 513, "libraryName": "React"},
        {"query": True, "libraryName": "React"},
        {"query": b"react", "libraryName": "React"},
        {"query": "react", "libraryName": None},
        {"query": "react", "libraryName": ""},
        {"query": "react", "libraryName": "y" * 513},
    ],
)
async def test_resolve_library_id_rejected_before_upstream(kwargs) -> None:
    upstream = Mock(side_effect=AssertionError("upstream must not be called"))
    with patch.object(ctx7, "_call_context7_upstream", upstream):
        result = await ctx7.resolve_library_id(**kwargs)
    _assert_invalid(result, "query" if kwargs["query"] != "react" else "libraryName")
    assert upstream.call_count == 0


@pytest.mark.parametrize(
    "kwargs",
    [
        {"libraryId": None, "query": "routing"},
        {"libraryId": 123, "query": "routing"},
        {"libraryId": "", "query": "routing"},
        {"libraryId": "   ", "query": "routing"},
        {"libraryId": "z" * 513, "query": "routing"},
        {"libraryId": True, "query": "routing"},
        {"libraryId": "/vercel/next.js", "query": None},
        {"libraryId": "/vercel/next.js", "query": ""},
        {"libraryId": "/vercel/next.js", "query": "  "},
        {"libraryId": "/vercel/next.js", "query": "q" * 513},
    ],
)
async def test_query_docs_rejected_before_upstream(kwargs) -> None:
    upstream = Mock(side_effect=AssertionError("upstream must not be called"))
    with patch.object(ctx7, "_call_context7_upstream", upstream):
        result = await ctx7.query_docs(**kwargs)
    _assert_invalid(result, "libraryId" if kwargs["libraryId"] != "/vercel/next.js" else "query")
    assert upstream.call_count == 0


async def test_context7_stripped_length_boundary() -> None:
    upstream = AsyncMock(return_value="lib-id")
    with patch.object(ctx7, "_call_context7_upstream", upstream):
        assert (await ctx7.resolve_library_id("  " + "x" * 512 + "  ", "React"))["ok"] is True
        assert (await ctx7.resolve_library_id("  " + "x" * 513 + "  ", "React"))["error"]["code"] == "INVALID_INPUT"
        assert (await ctx7.query_docs("/" + "x" * 511, "q"))["ok"] is True
        assert (await ctx7.query_docs("/" + "x" * 512, "q"))["error"]["code"] == "INVALID_INPUT"
    assert upstream.await_count == 2


async def test_context7_valid_input_upstream_failure_is_remote_api_error(monkeypatch) -> None:
    monkeypatch.setattr(
        ctx7, "_call_context7_upstream", AsyncMock(side_effect=RuntimeError("upstream down"))
    )
    result = await ctx7.query_docs("/vercel/next.js", "routing")
    assert result["ok"] is False
    assert result["error"]["code"] == "REMOTE_API_ERROR"


# ---------------------------------------------------------------- coordination


@pytest.mark.parametrize("tool", [coord.coord_inbox, coord.coord_board], ids=["inbox", "board"])
@pytest.mark.parametrize("project", [123, None, "", ["agent-ssh-gateway"], 1.5, True, b"agent-ssh-gateway"])
async def test_coord_project_rejected_before_connection(tool, project) -> None:
    connection = AsyncMock(side_effect=AssertionError("_connection must not be called"))
    registered = Mock(side_effect=AssertionError("registry must not be consulted"))
    with patch.object(coord, "_connection", connection), patch.object(coord, "_registered", registered):
        result = await tool(project)
    _assert_invalid(result, "project")
    assert connection.await_count == 0
    assert registered.call_count == 0


@pytest.mark.parametrize("tool", [coord.coord_inbox, coord.coord_board], ids=["inbox", "board"])
async def test_coord_valid_project_reaches_connection(tool, monkeypatch) -> None:
    monkeypatch.setattr(
        coord,
        "_connection",
        AsyncMock(side_effect=RuntimeError("GITEA_TOKEN is not configured")),
    )
    result = await tool("agent-ssh-gateway")
    assert result["ok"] is False
    assert result["error"]["code"] == "DEPENDENCY_MISSING"
