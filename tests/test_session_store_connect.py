"""Regression tests: SessionStore must prove connectivity at connect() time.

Root cause fixed here: ``connect()`` only created the SQLAlchemy engine
without opening a connection, so a gateway started while PostgreSQL was
down reported "Connected" while the pool held dead connections and
``/health`` stayed ``degraded`` forever (no reconnect path existed).
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.session_store import SessionStore


def _engine_mock(*, connect_side_effect=None, connect_result=None):
    """Build a MagicMock engine whose async connect() context is controllable."""
    engine = MagicMock()
    connection = AsyncMock()
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=connection)
    context.__aexit__ = AsyncMock(return_value=False)
    if connect_side_effect is not None:
        engine.connect.side_effect = connect_side_effect
    elif connect_result is not None:
        engine.connect.return_value = connect_result
    else:
        engine.connect.return_value = context
    engine.dispose = AsyncMock()
    return engine, connection


@pytest.mark.asyncio
async def test_connect_verifies_with_select_1():
    engine, connection = _engine_mock()
    with patch("app.session_store.create_async_engine", return_value=engine) as factory:
        store = SessionStore("postgresql+asyncpg://postgres:pw@db:5432/gateway")
        await store.connect()

    factory.assert_called_once()
    kwargs = factory.call_args.kwargs
    assert kwargs.get("pool_pre_ping") is True
    assert isinstance(kwargs.get("pool_recycle"), int) and kwargs["pool_recycle"] > 0
    connection.execute.assert_awaited_once()
    assert "SELECT 1" in str(connection.execute.await_args.args[0])
    assert store._engine is engine
    assert store.session_maker is not None


@pytest.mark.asyncio
async def test_connect_raises_and_disposes_when_probe_fails():
    engine, _connection = _engine_mock(connect_side_effect=OSError("db.internal refused"))
    with patch("app.session_store.create_async_engine", return_value=engine):
        store = SessionStore("postgresql+asyncpg://postgres:pw@db:5432/gateway")
        with pytest.raises(OSError):
            await store.connect()

    engine.dispose.assert_awaited_once()
    assert store._engine is None
    assert store.session_maker is None


@pytest.mark.asyncio
async def test_reconnect_replaces_engine_and_maker():
    old_engine, _ = _engine_mock()
    new_engine, new_connection = _engine_mock()
    with patch(
        "app.session_store.create_async_engine",
        side_effect=[old_engine, new_engine],
    ):
        store = SessionStore("postgresql+asyncpg://postgres:pw@db:5432/gateway")
        await store.connect()
        old_maker = store.session_maker
        # Simulate the pooled engine going dead after a healthy start.
        old_engine.connect.side_effect = OSError("db went down")
        await store.reconnect()

    old_engine.dispose.assert_awaited_once()
    assert store._engine is new_engine
    assert store.session_maker is not old_maker
    new_connection.execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_reconnect_keeps_healthy_engine():
    engine, _ = _engine_mock()
    with patch("app.session_store.create_async_engine", return_value=engine) as factory:
        store = SessionStore("postgresql+asyncpg://postgres:pw@db:5432/gateway")
        await store.connect()
        await store.reconnect()

    factory.assert_called_once()
    engine.dispose.assert_not_awaited()
    assert store._engine is engine


@pytest.mark.asyncio
async def test_reconnect_failure_leaves_store_disconnected():
    old_engine, _ = _engine_mock()
    bad_engine, _ = _engine_mock(connect_side_effect=OSError("db still down"))
    with patch(
        "app.session_store.create_async_engine",
        side_effect=[old_engine, bad_engine],
    ):
        store = SessionStore("postgresql+asyncpg://postgres:pw@db:5432/gateway")
        await store.connect()
        # Old engine dead, replacement also fails.
        old_engine.connect.side_effect = OSError("db went down")
        with pytest.raises(OSError):
            await store.reconnect()

    assert store._engine is None
    assert store.session_maker is None


@pytest.mark.asyncio
async def test_disconnect_clears_engine_and_maker():
    engine, _ = _engine_mock()
    with patch("app.session_store.create_async_engine", return_value=engine):
        store = SessionStore("postgresql+asyncpg://postgres:pw@db:5432/gateway")
        await store.connect()
        await store.disconnect()

    engine.dispose.assert_awaited_once()
    assert store._engine is None
    assert store.session_maker is None
