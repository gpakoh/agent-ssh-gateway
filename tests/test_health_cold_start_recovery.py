"""Cold-start recovery through /health.

If the gateway started while PostgreSQL was down, the lifespan must
keep a disconnected SessionStore and /health must reconnect it (and
restore persisted sessions) once PostgreSQL returns — instead of
reporting unavailable forever.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.routers import system


def _healthy_engine():
    engine = MagicMock()
    connection = AsyncMock()
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=connection)
    context.__aexit__ = AsyncMock(return_value=False)
    engine.connect.return_value = context
    engine.dispose = AsyncMock()
    return engine, connection


@pytest.mark.asyncio
async def test_probe_recovers_disconnected_store_and_restores_sessions():
    store = MagicMock()
    store._engine = None
    store._sessions_restored_after_recovery = False
    store.reconnect = AsyncMock()
    store.session_maker = MagicMock()
    healthy_engine, _ = _healthy_engine()

    async def _reconnect():
        store._engine = healthy_engine

    store.reconnect = AsyncMock(side_effect=_reconnect)
    state = MagicMock(session_store=store, manager=MagicMock())
    with (
        patch.object(system, "_state", state),
        patch(
            "app.main._restore_persisted_sessions",
            new=AsyncMock(return_value=(2, 0)),
        ) as restore,
    ):
        ok, failure = await system._probe_postgres()

    assert (ok, failure) == (True, None)
    store.reconnect.assert_awaited_once()
    restore.assert_awaited_once_with(store, state.manager)


@pytest.mark.asyncio
async def test_probe_stays_unavailable_when_reconnect_fails():
    store = MagicMock()
    store._engine = None
    store.reconnect = AsyncMock(side_effect=OSError("db still down"))
    state = MagicMock(session_store=store, manager=MagicMock())
    with patch.object(system, "_state", state):
        ok, failure = await system._probe_postgres()

    assert ok is False
    assert failure == "connect_error"
    store.reconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_probe_unavailable_when_store_missing():
    with patch.object(system, "_state", MagicMock(session_store=None)):
        ok, failure = await system._probe_postgres()

    assert (ok, failure) == (False, "unavailable")
