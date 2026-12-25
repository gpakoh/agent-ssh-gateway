"""Regression tests: /health postgres probe must attempt reconnect.

Root cause fixed here: when the gateway started while PostgreSQL was
down, the pooled engine stayed dead and every health probe failed
forever, even after PostgreSQL recovered. The probe now makes one
bounded reconnect attempt before reporting degraded.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.routers import system


def _store_with_engine(*, connect_side_effect=None):
    store = MagicMock()
    connection = AsyncMock()
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=connection)
    context.__aexit__ = AsyncMock(return_value=False)
    engine = MagicMock()
    engine.connect.return_value = context
    if connect_side_effect is not None:
        engine.connect.side_effect = connect_side_effect
    store._engine = engine
    store.reconnect = AsyncMock()
    return store


@pytest.mark.asyncio
async def test_probe_postgres_ok_without_reconnect():
    store = _store_with_engine()
    with patch.object(system, "_state", MagicMock(session_store=store)):
        ok, failure = await system._probe_postgres()

    assert (ok, failure) == (True, None)
    store.reconnect.assert_not_awaited()


@pytest.mark.asyncio
async def test_probe_postgres_reconnects_once_on_failure():
    store = _store_with_engine(connect_side_effect=OSError("db.internal refused"))
    healthy_engine = _store_with_engine()._engine

    # Real SessionStore.reconnect() replaces store._engine with a fresh
    # engine; model that so the re-probe hits the healthy engine.
    async def _reconnect():
        store._engine = healthy_engine

    store.reconnect = AsyncMock(side_effect=_reconnect)
    with patch.object(system, "_state", MagicMock(session_store=store)):
        ok, failure = await system._probe_postgres()

    assert (ok, failure) == (True, None)
    store.reconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_probe_postgres_reports_failure_when_reconnect_fails():
    store = _store_with_engine(connect_side_effect=OSError("db.internal refused"))
    store.reconnect = AsyncMock(side_effect=OSError("db still down"))
    with patch.object(system, "_state", MagicMock(session_store=store)):
        ok, failure = await system._probe_postgres()

    assert ok is False
    assert failure == "connect_error"
    store.reconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_probe_postgres_unavailable_when_store_missing():
    with patch.object(system, "_state", MagicMock(session_store=None)):
        ok, failure = await system._probe_postgres()

    assert (ok, failure) == (False, "unavailable")


@pytest.mark.asyncio
async def test_probe_postgres_reconnects_when_engine_missing():
    # Cold start: no engine was ever built. The probe must attempt a
    # reconnect instead of reporting unavailable forever.
    store = MagicMock()
    store._engine = None
    store._sessions_restored_after_recovery = False
    store.reconnect = AsyncMock(side_effect=OSError("db still down"))
    with patch.object(system, "_state", MagicMock(session_store=store)):
        ok, failure = await system._probe_postgres()

    assert ok is False
    assert failure == "connect_error"
    store.reconnect.assert_awaited_once()
