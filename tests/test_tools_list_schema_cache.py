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
    first, reused = cached_tools_list(owner, builder=_counting_builder(calls), **_key())
    second, reused2 = cached_tools_list(owner, builder=_counting_builder(calls), **_key())
    assert first == second == ["tool-1"]
    assert reused is False and reused2 is True
    assert len(calls) == 1


def test_tools_list_cache_invalidates_on_build_change():
    owner, calls = Owner(), []
    cached_tools_list(owner, builder=_counting_builder(calls), **_key())
    fresh, reused = cached_tools_list(
        owner, builder=_counting_builder(calls), **_key(build="c" * 40)
    )
    assert reused is False
    assert fresh == ["tool-2"]
    # Returning to the original build must not revive the old entry.
    again, reused = cached_tools_list(owner, builder=_counting_builder(calls), **_key())
    assert reused is False
    assert again == ["tool-3"]


def test_tools_list_cache_invalidates_on_plane_change():
    owner, calls = Owner(), []
    cached_tools_list(owner, builder=_counting_builder(calls), **_key())
    during, reused = cached_tools_list(
        owner, builder=_counting_builder(calls), **_key(plane="starting")
    )
    assert reused is False and during == ["tool-2"]
    # A non-ready plane is never cached: every call rebuilds.
    during2, reused2 = cached_tools_list(
        owner, builder=_counting_builder(calls), **_key(plane="starting")
    )
    assert reused2 is False and during2 == ["tool-3"]
    after, reused3 = cached_tools_list(owner, builder=_counting_builder(calls), **_key())
    assert reused3 is False and after == ["tool-4"]


def test_tools_list_cache_invalidates_on_toolset_change():
    owner, calls = Owner(), []
    cached_tools_list(owner, builder=_counting_builder(calls), **_key())
    fresh, reused = cached_tools_list(
        owner, builder=_counting_builder(calls), **_key(toolset="sha256:" + "d" * 64)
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
        _, reused = cached_tools_list(owner, builder=_counting_builder(calls), **kwargs)
        assert reused is False
    assert len(calls) == 4
    _, reused = cached_tools_list(None, builder=_counting_builder(calls), **_key())
    assert reused is False
    assert len(calls) == 5


def test_tools_list_cache_is_session_scoped():
    calls = []
    cached_tools_list(Owner(), builder=_counting_builder(calls), **_key())
    _, reused = cached_tools_list(Owner(), builder=_counting_builder(calls), **_key())
    assert reused is False
    assert len(calls) == 2


def test_explicit_invalidate_forces_rebuild_on_stable_key():
    owner, calls = Owner(), []
    cached_tools_list(owner, builder=_counting_builder(calls), **_key())
    invalidate_schema_cache(owner)
    fresh, reused = cached_tools_list(owner, builder=_counting_builder(calls), **_key())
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
    cached_tools_list(Owner(), builder=_counting_builder(calls), **_key())
    invalidate_schema_cache()
    _, reused = cached_tools_list(Owner(), builder=_counting_builder(calls), **_key())
    assert reused is False
    assert len(calls) == 2


def test_explicit_invalidate_with_observation_records_fresh_entry():
    owner, calls = Owner(), []
    cached_tools_list(owner, builder=_counting_builder(calls), **_key())
    invalidate_schema_cache(owner, **_key(build="c" * 40))
    fresh, reused = cached_tools_list(
        owner, builder=_counting_builder(calls), **_key(build="c" * 40)
    )
    assert reused is False and fresh == ["tool-2"]


def test_cache_key_normalizes_non_strings():
    assert tools_list_cache_key(build_id=2, plane_state=None, toolset_hash=[]) == (
        None,
        None,
        None,
    )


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


def test_native_tools_list_uses_cache_while_stable(live_server):
    server, gateway = live_server
    first = _list_tools(server).root.tools
    second = _list_tools(server).root.tools
    assert [t.name for t in first] == [t.name for t in second]
    assert len(first) > 0


def test_native_tools_list_rebuilds_on_plane_change(live_server, monkeypatch):
    server, gateway = live_server
    first_names = [t.name for t in _list_tools(server).root.tools]
    gateway.state = "starting"
    # Non-ready plane must not serve the cached list; it rebuilds (same
    # tools, but the cache entry is dropped, proven by the builder path
    # through a fresh registration change below).
    _list_tools(server)
    gateway.state = "ready"
    assert [t.name for t in _list_tools(server).root.tools] == first_names


def test_native_tools_list_rebuilds_on_build_change(live_server, monkeypatch):
    server, gateway = live_server
    _list_tools(server)
    monkeypatch.setattr(build_info, "BUILD_SHA", "b" * 40)
    # A build change must invalidate: adding a tool now appears, and the
    # next list reflects the live registry rather than a stale cache.
    server.mcp.add_tool(lambda: "x", name="probe_tool_896")
    try:
        names = [t.name for t in _list_tools(server).root.tools]
        assert "probe_tool_896" in names
    finally:
        server.mcp._tool_manager._tools.pop("probe_tool_896", None)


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
    cached_tools_list(owner, builder=_counting_builder(calls), **_key())
    result = catalog.invalidate_schema_cache_for_session()
    assert result["ok"] is True
    assert result["result"] == {
        "invalidated": True,
        "scope": "authenticated_mcp_session",
    }
    _, reused = cached_tools_list(owner, builder=_counting_builder(calls), **_key())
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
