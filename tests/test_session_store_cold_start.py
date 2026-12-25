"""Cold-start recovery: gateway started while PostgreSQL is down.

The previous behavior discarded the SessionStore when the initial
connect() failed, so /health could never recover and persisted SSH
sessions were never restored. The store must survive a failed initial
connect (disconnected, engine=None) and reconnect on demand.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.session_store import SessionStore


def _engine_mock(*, connect_side_effect=None):
    engine = MagicMock()
    connection = AsyncMock()
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=connection)
    context.__aexit__ = AsyncMock(return_value=False)
    if connect_side_effect is not None:
        engine.connect.side_effect = connect_side_effect
    else:
        engine.connect.return_value = context
    engine.dispose = AsyncMock()
    return engine, connection


@pytest.mark.asyncio
async def test_failed_initial_connect_keeps_disconnected_store():
    """A failed connect() must leave a usable disconnected store object."""
    engine, _ = _engine_mock(connect_side_effect=OSError("db down"))
    with patch("app.session_store.create_async_engine", return_value=engine):
        store = SessionStore("postgresql+asyncpg://postgres:pw@db:5432/gateway")
        with pytest.raises(OSError):
            await store.connect()

    # Store object survives (not discarded by the caller); engine cleared.
    assert store._engine is None
    assert store.session_maker is None


@pytest.mark.asyncio
async def test_reconnect_from_disconnected_store_connects():
    """reconnect() must work when the store was never successfully connected."""
    bad, _ = _engine_mock(connect_side_effect=OSError("db down"))
    good, good_connection = _engine_mock()
    with patch("app.session_store.create_async_engine", side_effect=[bad, good]):
        store = SessionStore("postgresql+asyncpg://postgres:pw@db:5432/gateway")
        with pytest.raises(OSError):
            await store.connect()
        await store.reconnect()

    assert store._engine is good
    assert store.session_maker is not None
    good_connection.execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_concurrent_reconnects_are_serialized():
    """Parallel reconnect() calls must not rebuild the engine concurrently."""
    connect_calls = []

    def _slow_engine_factory(*_args, **_kwargs):
        # Slow the engine's connect() so parallel reconnect() calls would
        # overlap if they were not serialized.
        engine, connection = _engine_mock()
        context = engine.connect.return_value
        connect_calls.append(1)

        async def _slow_enter(*_a, **_k):
            await asyncio.sleep(0.05)
            return connection

        context.__aenter__ = _slow_enter
        return engine

    with patch("app.session_store.create_async_engine", side_effect=_slow_engine_factory):
        store = SessionStore("postgresql+asyncpg://postgres:pw@db:5432/gateway")
        await asyncio.gather(*(store.reconnect() for _ in range(4)))

    # Exactly one engine build wins; the rest must wait and then see a
    # healthy store instead of racing to dispose/rebuild it.
    assert store._engine is not None
    assert store.session_maker is not None
    assert len(connect_calls) == 1
