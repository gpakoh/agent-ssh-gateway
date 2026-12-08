"""Real-Postgres regressions for fleet lease recovery (corrective r2).

These tests exercise the durable submission-state model (``legacy_unknown`` /
``never_attempted`` / ``attempted``) and the migration safety against a live
Postgres. They are skipped unless ``FLEET_TEST_PG_DSN`` is set, matching the
existing ``test_fleet_state.py`` convention.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest

import examples.mcp_server.fleet_state as fleet_state_module
from examples.mcp_server.fleet_state import FleetState, LeaseNotFoundError, WorkspaceFencedError

_OLD_SCHEMA: str = """
CREATE TABLE IF NOT EXISTS fleet_worker_pool (
    pool TEXT PRIMARY KEY,
    capacity INTEGER NOT NULL CHECK (capacity > 0),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS fleet_worker_lease (
    task_id TEXT PRIMARY KEY,
    pool TEXT NOT NULL REFERENCES fleet_worker_pool(pool) ON DELETE RESTRICT,
    lease_token UUID NOT NULL UNIQUE,
    coordinator_id TEXT NOT NULL,
    job_id TEXT UNIQUE,
    claimed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    heartbeat_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS fleet_task_outcome (
    task_id TEXT PRIMARY KEY,
    pool TEXT NOT NULL,
    job_id TEXT,
    status TEXT NOT NULL,
    exit_code INTEGER,
    result_json JSONB,
    reported_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


def _pg_dsn() -> str:
    dsn = os.environ.get("FLEET_TEST_PG_DSN", "").strip()
    if not dsn:
        pytest.skip("FLEET_TEST_PG_DSN not configured")
    return dsn


@pytest.fixture
async def schema_ready():
    dsn = _pg_dsn()
    state = FleetState(dsn)
    await state.ensure_schema()
    yield state
    if state._pool is not None:
        async with state._pool.acquire() as conn:
            await conn.execute("DELETE FROM fleet_worker_lease")
            await conn.execute("DELETE FROM fleet_task_outcome")
            await conn.execute("DELETE FROM fleet_lease_tombstone")
            await conn.execute("DELETE FROM fleet_worker_pool")
    await state.close()


class TestMigrationSemantics:
    """A pre-existing in-flight unbound lease must never be reclaimed."""

    async def _seed_old_schema_and_legacy_inflight(self, conn, pool_name, task_id, token):
        # Apply the pre-column schema, then insert a legacy *unbound* row that
        # represents a coordinator crash after a gateway dispatch but before
        # bind: this job really is in flight on the gateway.
        await conn.execute(
            "DROP TABLE IF EXISTS fleet_worker_lease CASCADE"
        )
        await conn.execute(
            "DROP TABLE IF EXISTS fleet_task_outcome CASCADE"
        )
        await conn.execute("DROP TABLE IF EXISTS fleet_worker_pool CASCADE")
        await conn.execute(_OLD_SCHEMA)
        await conn.execute(
            "INSERT INTO fleet_worker_pool(pool, capacity) VALUES($1, 2)",
            pool_name,
        )
        await conn.execute(
            """
            INSERT INTO fleet_worker_lease(
                task_id, pool, lease_token, coordinator_id
            ) VALUES($1, $2, $3::uuid, 'legacy-coord')
            """,
            task_id,
            pool_name,
            token,
        )

    async def test_legacy_inflight_unbound_row_is_not_reclaimed(
        self, schema_ready
    ):
        pool_name = f"test/r2/mig/{uuid.uuid4().hex[:8]}"
        task_id = f"legacy-inflight-{uuid.uuid4().hex[:8]}"
        token = str(uuid.uuid4())
        async with schema_ready._pool.acquire() as conn:
            await self._seed_old_schema_and_legacy_inflight(
                conn, pool_name, task_id, token
            )
            # production migration
            await conn.execute(fleet_state_module.SCHEMA_SQL)
            row = await conn.fetchrow(
                "SELECT submit_state, submit_attempted_at FROM fleet_worker_lease "
                "WHERE task_id = $1",
                task_id,
            )
            assert row["submit_state"] == "legacy_unknown", (
                "pre-existing row must be legacy_unknown, never never_attempted"
            )
            assert row["submit_attempted_at"] is None

        # A NEW acquire after migration must be explicitly never_attempted.
        fresh = await schema_ready.acquire_slot(
            pool_name=pool_name,
            task_id=f"fresh-{uuid.uuid4().hex[:8]}",
            coordinator_id="r2-coord",
            capacity=2,
        )
        assert fresh.acquired is True
        assert fresh.lease is not None
        assert fresh.lease.submit_state == "never_attempted"

        # Unbound reconcile must NOT reclaim the legacy_unknown in-flight row.
        unbound = await schema_ready.list_unbound_leases(pool_name=pool_name)
        legacy_tasks = {
            lease.task_id
            for lease in unbound
            if lease.submit_state == "legacy_unknown"
        }
        assert task_id in legacy_tasks
        # The legacy_unknown row must be refused by the release guard.
        released = await schema_ready.release_never_dispatched(
            task_id=task_id,
            lease_token=token,
        )
        assert released is False, (
            "legacy_unknown inflight row must never be released automatically"
        )
        # A fresh never_attempted row IS reclaimable (the actual leak fix).
        fresh_rows = [
            lease
            for lease in unbound
            if lease.submit_state == "never_attempted"
        ]
        assert fresh_rows, "expected a fresh never_attempted unbound row"
        for lease in fresh_rows:
            gone = await schema_ready.release_never_dispatched(
                task_id=lease.task_id,
                lease_token=lease.lease_token,
            )
            assert gone is True
            # A response-lost retry proves the exact same reclaim from the
            # durable lease tombstone without inserting another tombstone.
            assert await schema_ready.release_never_dispatched(
                task_id=lease.task_id,
                lease_token=lease.lease_token,
            ) is True
            async with schema_ready._pool.acquire() as conn:
                tombstones = await conn.fetch(
                    "SELECT task_id, submit_state, reason FROM fleet_lease_tombstone "
                    "WHERE lease_token = $1::uuid",
                    lease.lease_token,
                )
            assert len(tombstones) == 1
            assert tombstones[0]["task_id"] == lease.task_id
            assert tombstones[0]["submit_state"] == "never_attempted"
            assert tombstones[0]["reason"] == "never_dispatched_reclaimed"

            # A lease tombstone is not a terminal task outcome: the same task
            # may be safely admitted later with a fresh fence.
            replacement = await schema_ready.acquire_slot(
                pool_name=pool_name,
                task_id=lease.task_id,
                coordinator_id="r2-retry",
                capacity=2,
            )
            assert replacement.acquired is True
            assert replacement.lease is not None
            assert replacement.lease.lease_token != lease.lease_token
            assert await schema_ready.release_never_dispatched(
                task_id=replacement.lease.task_id,
                lease_token=replacement.lease.lease_token,
            ) is True
        after = await schema_ready.list_unbound_leases(pool_name=pool_name)
        assert task_id in {lease.task_id for lease in after}, (
            "legacy_unknown in-flight row must survive reconcile"
        )
        assert not {
            lease.task_id
            for lease in after
            if lease.submit_state == "never_attempted"
        }, "never_attempted rows must be reclaimable"

    async def test_marked_attempted_unbound_row_is_not_released(
        self, schema_ready
    ):
        pool_name = f"test/r2/attempt/{uuid.uuid4().hex[:8]}"
        task_id = f"attempted-{uuid.uuid4().hex[:8]}"
        token = str(uuid.uuid4())
        async with schema_ready._pool.acquire() as conn:
            await self._seed_old_schema_and_legacy_inflight(
                conn, pool_name, task_id, token
            )
            await conn.execute(fleet_state_module.SCHEMA_SQL)
            # Simulate a fresh acquire + transition to attempted.
            await conn.execute(
                """
                UPDATE fleet_worker_lease
                SET submit_state = 'never_attempted'
                WHERE task_id = $1
                """,
                task_id,
            )
            marked = await conn.fetchrow(
                fleet_state_module._MARK_SUBMIT_ATTEMPTED_SQL,
                task_id,
                token,
            )
            assert marked is not None
            assert marked["submit_state"] == "attempted"
            assert marked["submit_attempted_at"] is not None
        # The attempted unbound row must never be released by the guard.
        released = await schema_ready.release_never_dispatched(
            task_id=task_id, lease_token=token
        )
        assert released is False, "attempted unbound row must be retained"
        row = await schema_ready.get_lease(task_id)
        assert row is not None and row.submit_state == "attempted"


class TestRollingUpgradeCompatibility:
    """An old writer alive during a rolling deploy must never be mislabelled."""

    async def test_old_writer_after_migration_is_fail_closed_legacy_unknown(
        self, schema_ready
    ):
        pool_name = f"test/r2/roll/{uuid.uuid4().hex[:8]}"
        task_id = f"old-writer-{uuid.uuid4().hex[:8]}"
        token = str(uuid.uuid4())
        async with schema_ready._pool.acquire() as conn:
            # 1. OLD schema, no new columns.
            await conn.execute("DROP TABLE IF EXISTS fleet_worker_lease CASCADE")
            await conn.execute("DROP TABLE IF EXISTS fleet_task_outcome CASCADE")
            await conn.execute("DROP TABLE IF EXISTS fleet_worker_pool CASCADE")
            await conn.execute(_OLD_SCHEMA)
            await conn.execute(
                "INSERT INTO fleet_worker_pool(pool, capacity) VALUES($1, 2)",
                pool_name,
            )
            # 2. New migration applies completely.
            await conn.execute(fleet_state_module.SCHEMA_SQL)

            # DDL gate: the columns must be nullable with NO default, so an old
            # writer's INSERT that omits them yields NULL, never never_attempted,
            # and never breaks the INSERT itself.
            cols = await conn.fetch(
                "SELECT column_name, is_nullable, column_default "
                "FROM information_schema.columns "
                "WHERE table_name = 'fleet_worker_lease' "
                "  AND column_name IN ('submit_state', 'submit_attempted_at')"
            )
            colmap = {row["column_name"]: row for row in cols}
            assert set(colmap) == {"submit_state", "submit_attempted_at"}
            for row in cols:
                assert row["is_nullable"] == "YES", (
                    f"{row['column_name']} must stay nullable for old writers"
                )
                assert row["column_default"] is None, (
                    f"{row['column_name']} must have NO default; an old writer "
                    "must never get never_attempted automatically"
                )

            # 3. AFTER migration commit, an old binary (still alive during the
            # rolling deploy) inserts a lease without the new columns.
            await conn.execute(
                """
                INSERT INTO fleet_worker_lease(
                    task_id, pool, lease_token, coordinator_id
                ) VALUES($1, $2, $3::uuid, 'old-coord')
                """,
                task_id,
                pool_name,
                token,
            )
            row = await conn.fetchrow(
                "SELECT submit_state, submit_attempted_at FROM fleet_worker_lease "
                "WHERE task_id = $1",
                task_id,
            )
            assert row["submit_state"] is None, (
                "old-writer row must NOT become never_attempted (or any other "
                "reclaimable/auto-assigned state)"
            )
            assert row["submit_attempted_at"] is None

        # 4. New runtime/reconciler reads the row: it is unbound and unknown.
        unbound = await schema_ready.list_unbound_leases(pool_name=pool_name)
        old_row = next(
            (lease for lease in unbound if lease.task_id == task_id), None
        )
        assert old_row is not None, "old-writer row must be visible as unbound"
        assert old_row.submit_state is None
        assert old_row.submit_attempted_at is None

        # release_never_dispatched must NOT delete an unknown-state row.
        released = await schema_ready.release_never_dispatched(
            task_id=task_id, lease_token=token
        )
        assert released is False, (
            "unknown (NULL) submit_state must never be reclaimable"
        )
        surviving = await schema_ready.get_lease(task_id)
        assert surviving is not None and surviving.submit_state is None, (
            "unknown-state row must survive the unbound guard"
        )

        # list_unbound_leases already traversed the NULL row without error,
        # proving reconciliation does not crash on unknown state; re-list to
        # assert the row is still there (the sweep predicate skips it).
        again = await schema_ready.list_unbound_leases(pool_name=pool_name)
        assert task_id in {lease.task_id for lease in again}, (
            "sweep-relevant listing must still contain the unknown row"
        )

        # mark_submit_attempted is the re-dispatch gate: an unknown row cannot
        # be transitioned, so the runtime's submit() fail-closes instead of
        # double-dispatching an in-flight gateway job.
        with pytest.raises(
            LeaseNotFoundError, match="lease not found or token mismatch"
        ):
            await schema_ready.mark_submit_attempted(
                task_id=task_id, lease_token=token
            )

        # Cleanup the legacy row so the fixture teardown's DELETE is enough.
        async with schema_ready._pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM fleet_worker_lease WHERE task_id = $1", task_id
            )


class TestLeaseTombstoneSemantics:
    async def test_generation_reconcile_tombstones_exact_lease_once(self, schema_ready):
        pool_name = f"test/r2/generation/{uuid.uuid4().hex[:8]}"
        task_id = f"generation-{uuid.uuid4().hex[:8]}"
        admission = await schema_ready.acquire_slot(
            pool_name=pool_name,
            task_id=task_id,
            coordinator_id="old-coordinator",
            capacity=2,
        )
        assert admission.acquired and admission.lease is not None
        token = admission.lease.lease_token
        await schema_ready.mark_submit_attempted(task_id=task_id, lease_token=token)

        observed_at = datetime.now(UTC)
        old_activity = observed_at - timedelta(minutes=10)
        replacement_start = observed_at - timedelta(minutes=5)
        async with schema_ready._pool.acquire() as conn:
            await conn.execute(
                "UPDATE fleet_worker_lease SET claimed_at=$2, heartbeat_at=$2, "
                "submit_attempted_at=$2 WHERE task_id=$1",
                task_id,
                old_activity,
            )

        outcome = await schema_ready.reconcile_unbound_after_execution_plane_replacement(
            task_id=task_id,
            lease_token=token,
            expected_submit_state="attempted",
            gateway_started_at=replacement_start,
            executor_started_at=replacement_start,
            mcp_started_at=replacement_start,
            observed_at=observed_at,
            gateway_generation="gateway-new",
            executor_generation="executor-new",
            mcp_generation="mcp-new",
        )

        assert outcome is not None and outcome.status == "ambiguous"
        assert await schema_ready.get_lease(task_id) is None
        async with schema_ready._pool.acquire() as conn:
            tombstones = await conn.fetch(
                "SELECT task_id, submit_state, reason FROM fleet_lease_tombstone "
                "WHERE lease_token=$1::uuid",
                token,
            )
        assert len(tombstones) == 1
        assert tombstones[0]["task_id"] == task_id
        assert tombstones[0]["submit_state"] == "attempted"
        assert tombstones[0]["reason"] == "execution_plane_replaced_and_submission_unresolved"

        # Direct replay cannot create a second tombstone after the lease is gone.
        replay = await schema_ready.reconcile_unbound_after_execution_plane_replacement(
            task_id=task_id,
            lease_token=token,
            expected_submit_state="attempted",
            gateway_started_at=replacement_start,
            executor_started_at=replacement_start,
            mcp_started_at=replacement_start,
            observed_at=observed_at,
            gateway_generation="gateway-new",
            executor_generation="executor-new",
            mcp_generation="mcp-new",
        )
        assert replay is None
        async with schema_ready._pool.acquire() as conn:
            assert await conn.fetchval(
                "SELECT count(*) FROM fleet_lease_tombstone WHERE lease_token=$1::uuid",
                token,
            ) == 1


class TestRaceFailClosed:
    """acquire(never_attempted) -> reconcile deletes -> mark 0 rows -> no submit."""

    async def test_mark_after_concurrent_release_gets_zero_rows(
        self, schema_ready
    ):
        dsn = _pg_dsn()
        pool_name = f"test/r2/race/{uuid.uuid4().hex[:8]}"
        admission = await schema_ready.acquire_slot(
            pool_name=pool_name,
            task_id=f"race-{uuid.uuid4().hex[:8]}",
            coordinator_id="r2-coord",
            capacity=2,
        )
        assert admission.acquired and admission.lease is not None
        token = admission.lease.lease_token
        task_id = admission.lease.task_id
        assert admission.lease.submit_state == "never_attempted"

        state = FleetState(dsn)
        await state.ensure_schema()
        try:
            # Concurrent reconcile reclaims it (never_attempted, in pool scope).
            reclaimed = await state.release_never_dispatched(
                task_id=task_id, lease_token=token
            )
            assert reclaimed is True
            # The marker transition must now match 0 rows -> fail closed.
            with pytest.raises(
                LeaseNotFoundError, match="lease not found or token mismatch"
            ):
                await state.mark_submit_attempted(
                    task_id=task_id, lease_token=token
                )
        finally:
            await state.close()

@pytest.mark.asyncio
async def test_live_workspace_fence_races_admission_and_survives_restart():
    dsn = os.environ.get("FLEET_TEST_PG_DSN", "").strip()
    if not dsn:
        pytest.skip("FLEET_TEST_PG_DSN not configured")
    import asyncpg

    suffix = uuid.uuid4().hex[:12]
    task = "fence-target-" + suffix
    other = "fence-other-" + suffix
    race = "fence-race-" + suffix
    pool_a = "test/fence/a/" + suffix
    pool_b = "test/fence/b/" + suffix
    token = str(uuid.uuid4())
    race_token = str(uuid.uuid4())
    a, b = FleetState(dsn), FleetState(dsn)
    try:
        await a.ensure_schema()
        await a.configure_pool(pool_a, capacity=2)
        await b.configure_pool(pool_b, capacity=2)
        await a.acquire_workspace_fence(task_id=task, owner_id="maintenance", fence_token=token)
        await a.close()
        await a.ensure_schema()
        with pytest.raises(WorkspaceFencedError):
            await b.acquire_slot(pool_name=pool_b, task_id=task, coordinator_id="worker", capacity=2)
        # A legacy coordinator inserting directly must also be refused by SQL.
        pg = await b._ensure_pool()
        async with pg.acquire() as conn:
            with pytest.raises(asyncpg.PostgresError, match="workspace maintenance fence present"):
                await conn.fetchrow(fleet_state_module._INSERT_LEASE_SQL, task, pool_b, str(uuid.uuid4()), "old")
        assert (await b.acquire_slot(
            pool_name=pool_b, task_id=other, coordinator_id="worker", capacity=2,
        )).acquired
        with pytest.raises(WorkspaceFencedError, match="worker lease"):
            await a.acquire_workspace_fence(task_id=other, owner_id="maintenance", fence_token=token)
        results = await asyncio.gather(
            a.acquire_workspace_fence(task_id=race, owner_id="maintenance", fence_token=race_token),
            b.acquire_slot(pool_name=pool_b, task_id=race, coordinator_id="worker", capacity=2),
            return_exceptions=True,
        )
        assert sum(isinstance(item, WorkspaceFencedError) for item in results) == 1
        await a.release_workspace_fence(task_id=task, owner_id="maintenance", fence_token=token)
        # Free one test slot without affecting any other pool.
        lease = await b.get_lease(other)
        assert lease is not None
        await b.release_never_dispatched(task_id=other, lease_token=lease.lease_token)
        assert (await b.acquire_slot(
            pool_name=pool_a, task_id=task, coordinator_id="worker", capacity=2,
        )).acquired
    finally:
        pg = await a._ensure_pool()
        async with pg.acquire() as conn:
            await conn.execute("DELETE FROM fleet_workspace_fence WHERE task_id = ANY($1::text[])", [task, race])
            await conn.execute("DELETE FROM fleet_worker_lease WHERE pool = ANY($1::text[])", [pool_a, pool_b])
            await conn.execute("DELETE FROM fleet_lease_tombstone WHERE pool = ANY($1::text[])", [pool_a, pool_b])
            await conn.execute("DELETE FROM fleet_worker_pool WHERE pool = ANY($1::text[])", [pool_a, pool_b])
        await a.close()
        await b.close()
