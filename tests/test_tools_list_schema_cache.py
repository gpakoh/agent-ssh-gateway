"""Session-scoped tools/list cache and explicit schema-cache invalidation (#896).

Covers the native ``tools/list`` contract (which FastMCP does not expose as
a public override hook, so server.py re-registers the lowlevel handler)
and the explicit ``invalidate_schema_cache`` API. The cache must reuse a
list only while (build_id, plane_state, toolset_hash) is unchanged, and
must never weaken authorization: it only decides whether a fresh
server-side list may be reused.
"""

from __future__ import annotations

import asyncio

import pytest
from mcp import types
from mcp.server.fastmcp import FastMCP

from app import build_info
from examples.mcp_server.mcp_infra.adapters import catalog
from examples.mcp_server.mcp_infra.tool_registry import compute_toolset_hash
from examples.mcp_server.schema_cache import (
    cached_tools_list,
    invalidate_schema_cache,
    schema_etag,
    tools_list_cache_key,
)


class Owner:
    pass


class Gateway:
    def __init__(self) -> None:
        self.state = "ready"
        self.raise_health = False

    def health(self, *, timeout: int = 30) -> dict:
        assert timeout == 2
        if self.raise_health:
            raise OSError("no live Gateway")
        return {
            "ready": self.state == "ready",
            "command_plane": {"state": self.state},
        }


def _key(build="a" * 40, plane="ready", toolset="sha256:" + "b" * 64):
    return dict(build_id=build, plane_state=plane, toolset_hash=toolset)


def _counting_builder(calls):
    def build():
        calls.append(1)
        return [f"tool-{len(calls)}"]

    return build


def test_tools_list_cache_reuses_while_key_stable():
    owner, calls = Owner(), []
    first, reused = asyncio.run(
        cached_tools_list(owner, builder=_counting_builder(calls), **_key())
    )
    second, reused2 = asyncio.run(
        cached_tools_list(owner, builder=_counting_builder(calls), **_key())
    )
    assert first == second == ["tool-1"]
    assert reused is False and reused2 is True
    assert len(calls) == 1


def test_tools_list_cache_invalidates_on_build_change():
    owner, calls = Owner(), []
    asyncio.run(cached_tools_list(owner, builder=_counting_builder(calls), **_key()))
    fresh, reused = asyncio.run(
        cached_tools_list(owner, builder=_counting_builder(calls), **_key(build="c" * 40))
    )
    assert reused is False
    assert fresh == ["tool-2"]
    # Returning to the original build must not revive the old entry.
    again, reused = asyncio.run(
        cached_tools_list(owner, builder=_counting_builder(calls), **_key())
    )
    assert reused is False
    assert again == ["tool-3"]


def test_tools_list_cache_invalidates_on_plane_change():
    owner, calls = Owner(), []
    asyncio.run(cached_tools_list(owner, builder=_counting_builder(calls), **_key()))
    during, reused = asyncio.run(
        cached_tools_list(owner, builder=_counting_builder(calls), **_key(plane="starting"))
    )
    assert reused is False and during == ["tool-2"]
    # A non-ready plane is never cached: every call rebuilds.
    during2, reused2 = asyncio.run(
        cached_tools_list(owner, builder=_counting_builder(calls), **_key(plane="starting"))
    )
    assert reused2 is False and during2 == ["tool-3"]
    after, reused3 = asyncio.run(
        cached_tools_list(owner, builder=_counting_builder(calls), **_key())
    )
    assert reused3 is False and after == ["tool-4"]


def test_tools_list_cache_invalidates_on_toolset_change():
    owner, calls = Owner(), []
    asyncio.run(cached_tools_list(owner, builder=_counting_builder(calls), **_key()))
    fresh, reused = asyncio.run(
        cached_tools_list(
            owner, builder=_counting_builder(calls), **_key(toolset="sha256:" + "d" * 64)
        )
    )
    assert reused is False and fresh == ["tool-2"]


def test_tools_list_cache_never_caches_unknown_or_unbound():
    owner, calls = Owner(), []
    for kwargs in (
        _key(build="unknown"),
        _key(build=None),
        _key(plane=None),
        _key(toolset=None),
    ):
        _, reused = asyncio.run(
            cached_tools_list(owner, builder=_counting_builder(calls), **kwargs)
        )
        assert reused is False
    assert len(calls) == 4
    _, reused = asyncio.run(cached_tools_list(None, builder=_counting_builder(calls), **_key()))
    assert reused is False
    assert len(calls) == 5


def test_tools_list_cache_is_session_scoped():
    calls = []
    asyncio.run(cached_tools_list(Owner(), builder=_counting_builder(calls), **_key()))
    _, reused = asyncio.run(cached_tools_list(Owner(), builder=_counting_builder(calls), **_key()))
    assert reused is False
    assert len(calls) == 2


def test_explicit_invalidate_forces_rebuild_on_stable_key():
    owner, calls = Owner(), []
    asyncio.run(cached_tools_list(owner, builder=_counting_builder(calls), **_key()))
    invalidate_schema_cache(owner)
    fresh, reused = asyncio.run(
        cached_tools_list(owner, builder=_counting_builder(calls), **_key())
    )
    assert reused is False and fresh == ["tool-2"]


def test_explicit_invalidate_rotates_etag_nonce_on_stable_observation():
    owner = Owner()
    args = dict(
        auth_identity="principal-1",
        build_sha="a" * 40,
        plane_state="ready",
        toolset_hash="sha256:" + "b" * 64,
        request={},
        catalog={},
    )
    first = schema_etag(lifecycle_owner=owner, **args)
    assert schema_etag(lifecycle_owner=owner, **args) == first
    invalidate_schema_cache(owner)
    assert schema_etag(lifecycle_owner=owner, **args) != first


def test_explicit_invalidate_all_drops_every_session():
    calls = []
    asyncio.run(cached_tools_list(Owner(), builder=_counting_builder(calls), **_key()))
    invalidate_schema_cache()
    _, reused = asyncio.run(cached_tools_list(Owner(), builder=_counting_builder(calls), **_key()))
    assert reused is False
    assert len(calls) == 2


def test_explicit_invalidate_with_observation_records_fresh_entry():
    owner, calls = Owner(), []
    asyncio.run(cached_tools_list(owner, builder=_counting_builder(calls), **_key()))
    invalidate_schema_cache(owner, **_key(build="c" * 40))
    fresh, reused = asyncio.run(
        cached_tools_list(owner, builder=_counting_builder(calls), **_key(build="c" * 40))
    )
    assert reused is False and fresh == ["tool-2"]


def test_cache_key_normalizes_non_strings():
    assert tools_list_cache_key(build_id=2, plane_state=None, toolset_hash=[]) == (
        None,
        None,
        None,
    )


def test_write_back_discarded_when_invalidated_during_build():
    """An invalidation during the unlocked build must not be overwritten
    by the stale result when the builder returns (MAJOR 2 fencing)."""
    owner = Owner()

    def build():
        invalidate_schema_cache(owner)
        return ["stale"]

    result, reused = asyncio.run(cached_tools_list(owner, builder=build, **_key()))
    assert result == ["stale"] and reused is False
    calls = []
    fresh, reused2 = asyncio.run(
        cached_tools_list(owner, builder=_counting_builder(calls), **_key())
    )
    assert reused2 is False and fresh == ["tool-1"] and len(calls) == 1


@pytest.mark.asyncio
async def test_write_back_discarded_when_superseded_by_newer_key():
    """A newer reservation for a different key must survive an older
    build's write-back (last-writer-wins by reservation, not by finish)."""
    owner = Owner()

    async def build():
        await cached_tools_list(owner, builder=lambda: ["newer"], **_key(build="c" * 40))
        return ["stale"]

    result, reused = await cached_tools_list(owner, builder=build, **_key())
    assert result == ["stale"] and reused is False
    fresh, reused2 = await cached_tools_list(
        owner, builder=_counting_builder([]), **_key(build="c" * 40)
    )
    assert reused2 is True and fresh == ["newer"]


def test_cache_hit_returns_copy_not_cached_object():
    owner, calls = Owner(), []
    first, _ = asyncio.run(cached_tools_list(owner, builder=_counting_builder(calls), **_key()))
    first.append("mutated")
    second, reused = asyncio.run(
        cached_tools_list(owner, builder=_counting_builder(calls), **_key())
    )
    assert reused is True
    assert second == ["tool-1"]
    assert len(calls) == 1


def test_invalidate_schema_cache_registered_in_all_modes_and_scopes(monkeypatch):
    monkeypatch.setenv("MCP_CLIENT_SAFE_MODE", "true")
    from examples.mcp_server.tool_modes import TOOL_NAMES_BY_MODE, should_register_tool
    from examples.mcp_server.tool_scopes import get_required_scopes

    assert get_required_scopes("invalidate_schema_cache") == ["mcp:read"]
    for mode in TOOL_NAMES_BY_MODE:
        assert "invalidate_schema_cache" in TOOL_NAMES_BY_MODE[mode]
        assert should_register_tool("invalidate_schema_cache", mode)


@pytest.mark.asyncio
async def test_invalidate_schema_cache_tool_registered_on_fastmcp(monkeypatch):
    """Registration must go through register_tool -> FastMCP, and the
    protocol call must invalidate the bound session's cache."""
    from examples.mcp_server.mcp_infra import runtime

    fresh = FastMCP("invalidate-registration")
    monkeypatch.setattr(runtime, "_mcp", fresh)
    catalog.register_all()
    assert "invalidate_schema_cache" in {t.name for t in await fresh.list_tools()}

    from examples.mcp_server import server

    owner = Owner()
    monkeypatch.setattr(server, "_current_mcp_session", lambda: owner)
    calls = []
    await cached_tools_list(owner, builder=_counting_builder(calls), **_key())

    result = await fresh.call_tool("invalidate_schema_cache", {})
    assert result.isError is False
    assert result.structuredContent["result"] == {
        "invalidated": True,
        "scope": "authenticated_mcp_session",
    }
    _, reused = await cached_tools_list(owner, builder=_counting_builder(calls), **_key())
    assert reused is False and len(calls) == 2


@pytest.fixture
def live_server(monkeypatch):
    """server.py with a patched gateway client and canonical build id."""
    from examples.mcp_server import server

    gateway = Gateway()
    monkeypatch.setattr(server, "get_gateway_client", lambda: gateway)
    monkeypatch.setattr(build_info, "BUILD_SHA", "a" * 40)
    return server, gateway


def _list_tools(server):
    request = types.ListToolsRequest(
        method="tools/list",
        params=types.PaginatedRequestParams(cursor=None),
    )
    return asyncio.run(server.mcp._mcp_server.request_handlers[types.ListToolsRequest](request))


def _bound_server(live_server, monkeypatch):
    """Bind the native handler to a stable session owner and count builds.

    Without a request context ``_current_mcp_session()`` returns None and
    every call rebuilds, so these tests pin a stable owner and spy on
    ``FastMCP.list_tools`` (the builder) to prove reuse vs. rebuild.
    """
    server, gateway = live_server
    owner = Owner()
    monkeypatch.setattr(server, "_current_mcp_session", lambda: owner)
    builds = []
    original = FastMCP.list_tools

    def counting(instance):
        builds.append(1)
        return original(instance)

    monkeypatch.setattr(FastMCP, "list_tools", counting)
    return server, gateway, builds


def test_native_tools_list_uses_cache_while_stable(live_server, monkeypatch):
    server, gateway, builds = _bound_server(live_server, monkeypatch)
    first = _list_tools(server).root.tools
    second = _list_tools(server).root.tools
    assert [t.name for t in first] == [t.name for t in second]
    assert len(first) > 0
    assert len(builds) == 1


def test_native_tools_list_rebuilds_on_plane_change(live_server, monkeypatch):
    server, gateway, builds = _bound_server(live_server, monkeypatch)
    first_names = [t.name for t in _list_tools(server).root.tools]
    gateway.state = "starting"
    # Non-ready plane is uncacheable: every call rebuilds, and returning
    # to ready must not revive the pre-transition entry.
    _list_tools(server)
    _list_tools(server)
    gateway.state = "ready"
    assert [t.name for t in _list_tools(server).root.tools] == first_names
    assert len(builds) == 4


def test_native_tools_list_rebuilds_on_build_change(live_server, monkeypatch):
    server, gateway, builds = _bound_server(live_server, monkeypatch)
    _list_tools(server)
    monkeypatch.setattr(build_info, "BUILD_SHA", "b" * 40)
    # A build change must invalidate: adding a tool now appears, and the
    # next list reflects the live registry rather than a stale cache.
    server.mcp.add_tool(lambda: "x", name="probe_tool_896")
    try:
        names = [t.name for t in _list_tools(server).root.tools]
        assert "probe_tool_896" in names
        assert len(builds) == 2
    finally:
        server.mcp._tool_manager._tools.pop("probe_tool_896", None)


def test_native_tools_list_rebuilds_on_toolset_change(live_server, monkeypatch):
    server, gateway, builds = _bound_server(live_server, monkeypatch)
    _list_tools(server)
    server.mcp.add_tool(lambda: "x", name="probe_toolset_896")
    try:
        names = [t.name for t in _list_tools(server).root.tools]
        assert "probe_toolset_896" in names
        assert len(builds) == 2
    finally:
        server.mcp._tool_manager._tools.pop("probe_toolset_896", None)


def test_native_tools_list_explicit_invalidation_rebuilds(live_server, monkeypatch):
    server, gateway, builds = _bound_server(live_server, monkeypatch)
    _list_tools(server)
    _list_tools(server)
    assert len(builds) == 1
    invalidate_schema_cache(server._current_mcp_session())
    _list_tools(server)
    assert len(builds) == 2


def test_native_tools_list_unbound_owner_always_rebuilds(live_server):
    server, gateway = live_server
    builds = []
    original = FastMCP.list_tools

    def counting(instance):
        builds.append(1)
        return original(instance)

    import unittest.mock as mock

    with mock.patch.object(FastMCP, "list_tools", counting):
        _list_tools(server)
        _list_tools(server)
    assert len(builds) == 2


def test_current_build_sha_maps_unknown_to_none(monkeypatch):
    monkeypatch.setattr(build_info, "BUILD_SHA", "unknown")
    assert build_info.current_build_sha() is None
    monkeypatch.setattr(build_info, "BUILD_SHA", "a" * 40)
    assert build_info.current_build_sha() == "a" * 40


def test_invalidate_schema_cache_tool_reports_unbound_without_owner(monkeypatch):
    monkeypatch.setattr(catalog, "server_attr", lambda name: None)
    result = catalog.invalidate_schema_cache_for_session()
    assert result["ok"] is True
    assert result["result"]["invalidated"] is False
    assert result["result"]["scope"] == "none"


def test_invalidate_schema_cache_tool_invalidates_bound_session(monkeypatch):
    owner = Owner()
    monkeypatch.setattr(
        catalog,
        "server_attr",
        lambda name: (lambda: owner) if name == "_current_mcp_session" else None,
    )
    calls = []
    asyncio.run(cached_tools_list(owner, builder=_counting_builder(calls), **_key()))
    result = catalog.invalidate_schema_cache_for_session()
    assert result["ok"] is True
    assert result["result"] == {
        "invalidated": True,
        "scope": "authenticated_mcp_session",
    }
    _, reused = asyncio.run(cached_tools_list(owner, builder=_counting_builder(calls), **_key()))
    assert reused is False
    assert len(calls) == 2


def test_unknown_build_is_uncacheable_through_canonical_source(monkeypatch):
    """A truly unknown build (not baked) must fail closed, not mint a lease."""
    instance = FastMCP("unknown-build")

    def health() -> str:
        return "healthy"

    instance._tool_manager.add_tool(health, name="health")
    owner = Owner()
    gateway = Gateway()
    mapping = {
        "mcp": instance,
        "_unavailable_tool_reasons": lambda: {},
        "_current_mcp_lifecycle_owner": lambda: owner,
        "_current_mcp_session": lambda: owner,
        "_current_auth_reuse_key": lambda: "principal-1",
        "get_gateway_client": lambda: gateway,
        "compute_toolset_hash": compute_toolset_hash,
    }
    monkeypatch.setattr(catalog, "server_attr", lambda name: mapping[name])
    monkeypatch.setattr(build_info, "BUILD_SHA", "unknown")
    result = catalog.gateway_catalog(tool_name="health", include_schema=True)["result"]
    assert result["schema_cache"]["state"] == "uncacheable"
    assert result["schema_cache"]["etag"] is None
    assert "input_schema" in result["tools"][0]
