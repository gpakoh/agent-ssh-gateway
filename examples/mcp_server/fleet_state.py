"""Durable multi-coordinator fleet admission state backed by Postgres.

This module is intentionally independent from the read-only Postgres MCP
adapter. Fleet coordination is control-plane state and needs transactional
writes; user-facing ``postgres_*`` tools must remain read-only.

Core invariants
---------------
* Lease rows are the source of truth for active capacity. There is no mutable
  ``active`` counter to drift or double-decrement.
* Admission is serialized per pool with ``SELECT ... FOR UPDATE`` and counts
  committed lease rows inside the same transaction.
* ``task_id`` is globally unique. Re-acquiring the same task is idempotent and
  never consumes a second slot.
* A random ``lease_token`` guards bind/heartbeat/complete operations against a
  stale coordinator releasing or mutating a newer lease.
* This layer has deliberately NO age-only stale reaper. A heartbeat timestamp
  is diagnostic evidence, not proof a gateway-owned worker is dead. Recovery
  must first prove job/process liveness elsewhere and then call a terminal
  completion/reconciliation operation.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final

import asyncpg

DEFAULT_POOL_CAPACITY: Final = 2
MAX_NAME_LENGTH: Final = 200
MIN_GENERATION_RECONCILIATION_QUIESCENCE_SECONDS: Final = 0
TERMINAL_STATUSES: Final[frozenset[str]] = frozenset(
    {
        "needs-review",
        "completed",
        "failed",
        "cancelled",
        "ambiguous",
        "rate-limited",
        "startup-timeout",
        "run-timeout",
        "resource-exhausted",
        "blocked",
        "error",
    }
)

# Submission state discriminates a never-submitted acquire from a lease whose
# coordinator crashed between gateway dispatch and job bind. Only
# NEVER_ATTEMPTED leases are automatically reclaimable.
LEGACY_UNKNOWN: Final = "legacy_unknown"
NEVER_ATTEMPTED: Final = "never_attempted"
ATTEMPTED: Final = "attempted"

SCHEMA_SQL: Final = """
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
    submit_state TEXT,
    submit_attempted_at TIMESTAMPTZ,
    job_id TEXT UNIQUE,
    claimed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    heartbeat_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_fleet_worker_lease_pool
    ON fleet_worker_lease(pool);

-- Persistent per-task maintenance fence. A process crash does not clear it.
CREATE TABLE IF NOT EXISTS fleet_workspace_fence (
    task_id TEXT PRIMARY KEY,
    fence_token UUID NOT NULL UNIQUE,
    owner_id TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- All lease inserts (including old coordinators) serialize with fence
-- creation on the same global task identity, independent of pool.
CREATE OR REPLACE FUNCTION fleet_guard_workspace_lease() RETURNS trigger
LANGUAGE plpgsql AS $fleet_workspace_guard$
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('fleet_workspace:' || NEW.task_id, 0));
    IF EXISTS (SELECT 1 FROM fleet_workspace_fence WHERE task_id = NEW.task_id) THEN
        RAISE EXCEPTION 'workspace maintenance fence present' USING ERRCODE = '55000';
    END IF;
    RETURN NEW;
END;
$fleet_workspace_guard$;
DROP TRIGGER IF EXISTS fleet_guard_workspace_lease ON fleet_worker_lease;
CREATE TRIGGER fleet_guard_workspace_lease BEFORE INSERT ON fleet_worker_lease
FOR EACH ROW EXECUTE FUNCTION fleet_guard_workspace_lease();

CREATE TABLE IF NOT EXISTS fleet_task_outcome (
    task_id TEXT PRIMARY KEY,
    pool TEXT NOT NULL,
    job_id TEXT,
    status TEXT NOT NULL,
    exit_code INTEGER,
    result_json JSONB,
    reported_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS fleet_lease_tombstone (
    lease_token UUID PRIMARY KEY,
    task_id TEXT NOT NULL,
    pool TEXT NOT NULL,
    submit_state TEXT,
    reason TEXT NOT NULL,
    reclaimed_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_fleet_lease_tombstone_task
    ON fleet_lease_tombstone(task_id);

-- ---------------------------------------------------------------
-- Durable migration to an explicit submission state.
--
-- submit_state discriminates submitted vs never-submitted leases so a
-- crash between "dispatch to gateway" and "bind job" cannot be confused
-- with a never-submitted leak:
--   * legacy_unknown   -- pre-existing rows from before this migration; the
--                        dispatcher cannot prove they were never dispatched,
--                        so they are NEVER automatically reclaimed.
--   * never_attempted  -- inserted only by a fresh acquire_slot; the ONLY
--                        automatically reclaimable state.
--   * attempted        -- set by the atomic token-fenced transition right
--                        before the first gateway dispatch.
--
-- Race safety: the ALTER ADD COLUMN takes an ACCESS EXCLUSIVE lock and the
-- whole SCHEMA_SQL runs in one implicit transaction, so no concurrent insert
-- interleaves. Afterwards new acquires always supply submit_state explicitly
-- (never NULL), so a later re-run of this backfill (WHERE submit_state IS
-- NULL) can never mislabel a freshly-inserted row.
-- ---------------------------------------------------------------
ALTER TABLE fleet_worker_lease
    ADD COLUMN IF NOT EXISTS submit_state TEXT;
ALTER TABLE fleet_worker_lease
    ADD COLUMN IF NOT EXISTS submit_attempted_at TIMESTAMPTZ;

UPDATE fleet_worker_lease
SET submit_state = 'legacy_unknown'
WHERE submit_state IS NULL;
"""

_POOL_INSERT_SQL: Final = """
INSERT INTO fleet_worker_pool(pool, capacity, updated_at)
VALUES($1, $2, now())
ON CONFLICT (pool) DO NOTHING
"""

_POOL_UPDATE_CAPACITY_SQL: Final = """
UPDATE fleet_worker_pool
SET capacity = $2, updated_at = now()
WHERE pool = $1
"""

_POOL_LOCK_SQL: Final = """
SELECT capacity
FROM fleet_worker_pool
WHERE pool = $1
FOR UPDATE
"""

_LEASE_COLUMNS: Final = (
    "task_id, pool, lease_token::text AS lease_token, coordinator_id, "
    "submit_state, submit_attempted_at, job_id, claimed_at, heartbeat_at"
)

_LEASE_SELECT: Final = f"SELECT {_LEASE_COLUMNS} FROM fleet_worker_lease"
_LEASE_RETURNING: Final = f"RETURNING {_LEASE_COLUMNS}"

_WORKSPACE_LOCK_SQL: Final = """
SELECT pg_advisory_xact_lock(hashtextextended('fleet_workspace:' || $1::text, 0))
"""
_GET_WORKSPACE_FENCE_SQL: Final = """
SELECT task_id, fence_token::text AS fence_token, owner_id, created_at
FROM fleet_workspace_fence WHERE task_id = $1
"""
_INSERT_WORKSPACE_FENCE_SQL: Final = """
INSERT INTO fleet_workspace_fence(task_id, fence_token, owner_id)
VALUES($1, $2::uuid, $3)
RETURNING task_id, fence_token::text AS fence_token, owner_id, created_at
"""
_DELETE_WORKSPACE_FENCE_SQL: Final = """
DELETE FROM fleet_workspace_fence
WHERE task_id = $1 AND fence_token = $2::uuid AND owner_id = $3
"""

_GET_LEASE_SQL: Final = _LEASE_SELECT + " WHERE task_id = $1"

_GET_LEASE_FOR_UPDATE_SQL: Final = _LEASE_SELECT + " WHERE task_id = $1 FOR UPDATE"

_COUNT_LEASES_SQL: Final = "SELECT count(*) FROM fleet_worker_lease WHERE pool = $1"

_INSERT_LEASE_SQL: Final = f"""
INSERT INTO fleet_worker_lease(
    task_id, pool, lease_token, coordinator_id, submit_state
)
VALUES($1, $2, $3::uuid, $4, 'never_attempted')
ON CONFLICT (task_id) DO NOTHING
{_LEASE_RETURNING}
"""

_BIND_JOB_SQL: Final = f"""
UPDATE fleet_worker_lease
SET job_id = $3, heartbeat_at = now()
WHERE task_id = $1 AND lease_token = $2::uuid AND job_id IS NULL
{_LEASE_RETURNING}
"""

_MARK_SUBMIT_ATTEMPTED_SQL: Final = f"""
UPDATE fleet_worker_lease
SET submit_state = 'attempted', submit_attempted_at = now(), heartbeat_at = now()
WHERE task_id = $1 AND lease_token = $2::uuid
  AND job_id IS NULL AND submit_state = 'never_attempted'
{_LEASE_RETURNING}
"""

# Only a lease that was never attempted may be reclaimed by the unbound sweep.
# legacy_unknown and attempted unbound leases are never released here.
_RELEASE_NEVER_DISPATCHED_SQL: Final = """
DELETE FROM fleet_worker_lease
WHERE task_id = $1 AND lease_token = $2::uuid
  AND job_id IS NULL AND submit_state = 'never_attempted'
"""

_GET_LEASE_TOMBSTONE_SQL: Final = """
SELECT lease_token::text AS lease_token, task_id, pool, submit_state, reason, reclaimed_at
FROM fleet_lease_tombstone
WHERE lease_token = $1::uuid
"""

_INSERT_LEASE_TOMBSTONE_SQL: Final = """
INSERT INTO fleet_lease_tombstone(lease_token, task_id, pool, submit_state, reason)
VALUES($1::uuid, $2, $3, $4, $5)
ON CONFLICT (lease_token) DO NOTHING
RETURNING lease_token::text AS lease_token, task_id, pool, submit_state, reason, reclaimed_at
"""

_GET_UNBOUND_LEASES_SQL: Final = (
    _LEASE_SELECT + " WHERE job_id IS NULL AND pool = $1"
)

_HEARTBEAT_SQL: Final = """
UPDATE fleet_worker_lease
SET heartbeat_at = now(), coordinator_id = $3
WHERE task_id = $1 AND lease_token = $2::uuid
RETURNING heartbeat_at
"""

_UPSERT_OUTCOME_SQL: Final = """
INSERT INTO fleet_task_outcome(
    task_id, pool, job_id, status, exit_code, result_json, reported_at
)
VALUES($1, $2, $3, $4, $5, $6::jsonb, now())
ON CONFLICT (task_id) DO UPDATE
SET pool = EXCLUDED.pool,
    job_id = EXCLUDED.job_id,
    status = EXCLUDED.status,
    exit_code = EXCLUDED.exit_code,
    result_json = EXCLUDED.result_json,
    reported_at = now()
"""

_DELETE_LEASE_SQL: Final = """
DELETE FROM fleet_worker_lease
WHERE task_id = $1 AND lease_token = $2::uuid
"""

_GET_OUTCOME_SQL: Final = """
SELECT task_id, pool, job_id, status, exit_code, result_json, reported_at
FROM fleet_task_outcome
WHERE task_id = $1
"""

_GET_LEASE_BY_JOB_SQL: Final = _LEASE_SELECT + " WHERE job_id = $1"

_GET_BOUND_LEASES_SQL: Final = (
    _LEASE_SELECT + " WHERE job_id IS NOT NULL AND pool = $1"
)


class FleetStateError(RuntimeError):
    """Base error for durable fleet state operations."""


class LeaseConflictError(FleetStateError):
    """The task/job is already associated with a conflicting lease."""


class WorkspaceFencedError(FleetStateError):
    """Task admission or maintenance is blocked by a conflicting durable fence."""


class LeaseNotFoundError(FleetStateError):
    """No lease exists for the requested task/token pair."""


class PoolCapacityMismatchError(FleetStateError):
    """Coordinators disagree about the configured capacity for one pool."""


class TaskAlreadyTerminalError(FleetStateError):
    """The task_id already has a durable terminal outcome and cannot be re-admitted."""


@dataclass(frozen=True)
class WorkerLease:
    task_id: str
    pool: str
    lease_token: str
    coordinator_id: str
    job_id: str | None
    claimed_at: datetime | None
    heartbeat_at: datetime | None
    submit_state: str | None = None
    submit_attempted_at: datetime | None = None


@dataclass(frozen=True)
class WorkspaceFence:
    task_id: str
    fence_token: str
    owner_id: str
    created_at: datetime


@dataclass(frozen=True)
class AdmissionResult:
    acquired: bool
    existing: bool
    capacity: int
    active: int
    lease: WorkerLease | None


@dataclass(frozen=True)
class PoolSnapshot:
    pool: str
    capacity: int
    active: int


@dataclass(frozen=True)
class TaskOutcome:
    task_id: str
    pool: str
    job_id: str | None
    status: str
    exit_code: int | None
    result: Any
    reported_at: datetime | None


def _require_name(value: str, label: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a string")
    value = value.strip()
    if not value or len(value) > MAX_NAME_LENGTH or "\x00" in value:
        raise ValueError(f"{label} must be 1..{MAX_NAME_LENGTH} non-NUL characters")
    return value


def _require_capacity(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError("capacity must be a positive integer")
    return value


def _require_aware_datetime(value: datetime, label: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{label} must be a timezone-aware datetime")
    return value


def _lease_from_row(row: Any) -> WorkerLease:
    return WorkerLease(
        task_id=row["task_id"],
        pool=row["pool"],
        lease_token=str(row["lease_token"]),
        coordinator_id=row["coordinator_id"],
        job_id=row["job_id"],
        claimed_at=row.get("claimed_at"),
        heartbeat_at=row.get("heartbeat_at"),
        submit_state=row.get("submit_state"),
        submit_attempted_at=row.get("submit_attempted_at"),
    )


class FleetState:
    """Transactional Postgres store for shared worker admission and outcomes."""

    def __init__(
        self,
        dsn: str | None = None,
        *,
        min_size: int = 1,
        max_size: int = 5,
        command_timeout: float = 10.0,
    ) -> None:
        if dsn is not None and not dsn.strip():
            raise ValueError("dsn must be non-empty when provided")
        # asyncpg deliberately accepts dsn=None and then resolves the standard
        # PGHOST/PGPORT/PGDATABASE/PGUSER/PGPASSWORD environment variables.
        # FleetRuntime validates that the required PG* identity fields exist
        # before choosing this path, so None here is explicit configuration,
        # not an accidental localhost fallback.
        self._dsn = dsn
        self._min_size = min_size
        self._max_size = max_size
        self._command_timeout = command_timeout
        self._pool: asyncpg.Pool | None = None

    async def _ensure_pool(self) -> asyncpg.Pool:
        if self._pool is None:
            self._pool = await asyncpg.create_pool(
                dsn=self._dsn,
                min_size=self._min_size,
                max_size=self._max_size,
                command_timeout=self._command_timeout,
                server_settings={"statement_timeout": str(int(self._command_timeout * 1000))},
            )
        return self._pool

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    async def ensure_schema(self) -> None:
        pool = await self._ensure_pool()
        async with pool.acquire() as conn:
            await conn.execute(SCHEMA_SQL)

    async def acquire_slot(
        self,
        *,
        pool_name: str,
        task_id: str,
        coordinator_id: str,
        capacity: int = DEFAULT_POOL_CAPACITY,
    ) -> AdmissionResult:
        """Atomically admit one task or return a full-pool result.

        Repeated admission of the same global task_id returns the existing
        lease and never consumes another slot. No stale rows are reaped here.
        """
        pool_name = _require_name(pool_name, "pool_name")
        task_id = _require_name(task_id, "task_id")
        coordinator_id = _require_name(coordinator_id, "coordinator_id")
        capacity = _require_capacity(capacity)

        pg_pool = await self._ensure_pool()
        async with pg_pool.acquire() as conn, conn.transaction():
            await conn.execute(_POOL_INSERT_SQL, pool_name, capacity)
            pool_row = await conn.fetchrow(_POOL_LOCK_SQL, pool_name)
            if pool_row is None:  # pragma: no cover - impossible after insert
                raise FleetStateError(f"pool row disappeared: {pool_name}")
            effective_capacity = int(pool_row["capacity"])
            if effective_capacity != capacity:
                raise PoolCapacityMismatchError(
                    f"pool {pool_name!r} capacity is {effective_capacity}, "
                    f"coordinator requested {capacity}"
                )

            await conn.execute(_WORKSPACE_LOCK_SQL, task_id)
            if await conn.fetchrow(_GET_WORKSPACE_FENCE_SQL, task_id) is not None:
                raise WorkspaceFencedError("task workspace maintenance fence present")
            existing = await conn.fetchrow(_GET_LEASE_SQL, task_id)
            if existing is not None:
                lease = _lease_from_row(existing)
                if lease.pool != pool_name:
                    raise LeaseConflictError(
                        f"task {task_id!r} already leased in pool {lease.pool!r}"
                    )
                active = int(await conn.fetchval(_COUNT_LEASES_SQL, pool_name))
                return AdmissionResult(True, True, effective_capacity, active, lease)

            terminal = await conn.fetchrow(_GET_OUTCOME_SQL, task_id)
            if terminal is not None:
                raise TaskAlreadyTerminalError(
                    f"task {task_id!r} already has terminal status {terminal['status']!r}"
                )

            active = int(await conn.fetchval(_COUNT_LEASES_SQL, pool_name))
            if active >= effective_capacity:
                return AdmissionResult(False, False, effective_capacity, active, None)

            token = str(uuid.uuid4())
            inserted = await conn.fetchrow(
                _INSERT_LEASE_SQL,
                task_id,
                pool_name,
                token,
                coordinator_id,
            )
            if inserted is None:
                # A task_id can race across different pool rows. The global PK
                # is the final authority; fetch the winner and return/raise
                # without consuming capacity in this pool.
                winner = await conn.fetchrow(_GET_LEASE_SQL, task_id)
                if winner is None:  # pragma: no cover - would indicate DB corruption
                    raise FleetStateError("task lease insert lost without a visible winner")
                lease = _lease_from_row(winner)
                if lease.pool != pool_name:
                    raise LeaseConflictError(
                        f"task {task_id!r} concurrently leased in pool {lease.pool!r}"
                    )
                active = int(await conn.fetchval(_COUNT_LEASES_SQL, pool_name))
                return AdmissionResult(True, True, effective_capacity, active, lease)

            return AdmissionResult(
                True,
                False,
                effective_capacity,
                active + 1,
                _lease_from_row(inserted),
            )

    async def acquire_workspace_fence(
        self, *, task_id: str, owner_id: str, fence_token: str,
    ) -> WorkspaceFence:
        """Reserve exactly one task against fleet admission; never reaps a lease.

        The caller supplies a durable operation token for idempotent retry.
        This only fences fleet admission, not filesystem or delivery writers.
        No deletion is authorized by acquiring it. No age-based release.
        """
        task_id = _require_name(task_id, "task_id")
        owner_id = _require_name(owner_id, "owner_id")
        fence_token = str(uuid.UUID(fence_token))
        pg_pool = await self._ensure_pool()
        async with pg_pool.acquire() as conn, conn.transaction():
            await conn.execute(_WORKSPACE_LOCK_SQL, task_id)
            if await conn.fetchrow(_GET_LEASE_SQL, task_id) is not None:
                raise WorkspaceFencedError("task has a worker lease")
            row = await conn.fetchrow(_GET_WORKSPACE_FENCE_SQL, task_id)
            if row is not None:
                if row["fence_token"] != fence_token or row["owner_id"] != owner_id:
                    raise WorkspaceFencedError("workspace fence owned by another operation")
            else:
                row = await conn.fetchrow(_INSERT_WORKSPACE_FENCE_SQL, task_id, fence_token, owner_id)
                if row is None:
                    raise FleetStateError("workspace fence insert returned no row")
            return WorkspaceFence(row["task_id"], row["fence_token"], row["owner_id"], row["created_at"])

    async def release_workspace_fence(
        self, *, task_id: str, owner_id: str, fence_token: str,
    ) -> None:
        """Exact-token release only after caller reconciles its operation."""
        task_id = _require_name(task_id, "task_id")
        owner_id = _require_name(owner_id, "owner_id")
        fence_token = str(uuid.UUID(fence_token))
        pg_pool = await self._ensure_pool()
        async with pg_pool.acquire() as conn, conn.transaction():
            await conn.execute(_WORKSPACE_LOCK_SQL, task_id)
            result = await conn.execute(_DELETE_WORKSPACE_FENCE_SQL, task_id, fence_token, owner_id)
            if result != "DELETE 1":
                raise WorkspaceFencedError("workspace fence missing or identity changed")

    async def bind_job(self, *, task_id: str, lease_token: str, job_id: str) -> WorkerLease:
        """Bind a gateway job exactly once to an admitted task lease."""
        task_id = _require_name(task_id, "task_id")
        lease_token = _require_name(lease_token, "lease_token")
        job_id = _require_name(job_id, "job_id")

        pg_pool = await self._ensure_pool()
        async with pg_pool.acquire() as conn, conn.transaction():
            current = await conn.fetchrow(_GET_LEASE_FOR_UPDATE_SQL, task_id)
            if current is None:
                raise LeaseNotFoundError(f"no lease for task {task_id!r}")
            lease = _lease_from_row(current)
            if lease.lease_token != lease_token:
                raise LeaseConflictError("lease token mismatch")
            if lease.job_id is not None:
                if lease.job_id == job_id:
                    return lease
                raise LeaseConflictError(
                    f"task {task_id!r} already bound to job {lease.job_id!r}"
                )
            try:
                updated = await conn.fetchrow(_BIND_JOB_SQL, task_id, lease_token, job_id)
            except asyncpg.UniqueViolationError as exc:
                raise LeaseConflictError(f"job_id {job_id!r} is already bound") from exc
            if updated is None:
                raise LeaseConflictError("lease changed while binding job")
            return _lease_from_row(updated)

    async def heartbeat(
        self,
        *,
        task_id: str,
        lease_token: str,
        coordinator_id: str,
    ) -> datetime | None:
        task_id = _require_name(task_id, "task_id")
        lease_token = _require_name(lease_token, "lease_token")
        coordinator_id = _require_name(coordinator_id, "coordinator_id")
        pg_pool = await self._ensure_pool()
        async with pg_pool.acquire() as conn:
            row = await conn.fetchrow(
                _HEARTBEAT_SQL,
                task_id,
                lease_token,
                coordinator_id,
            )
        if row is None:
            raise LeaseNotFoundError("lease not found or token mismatch")
        return row.get("heartbeat_at")

    async def complete_task(
        self,
        *,
        task_id: str,
        lease_token: str,
        status: str,
        exit_code: int | None = None,
        result: Any = None,
        expected_job_id: str | None = None,
    ) -> TaskOutcome:
        """Persist terminal outcome and release the slot atomically.

        Callers must first establish terminal worker/job state. This method
        intentionally accepts only terminal statuses and has no timeout-based
        force-release path.
        """
        task_id = _require_name(task_id, "task_id")
        lease_token = _require_name(lease_token, "lease_token")
        status = _require_name(status, "status")
        if status not in TERMINAL_STATUSES:
            raise ValueError(f"status {status!r} is not terminal")
        if expected_job_id is not None:
            expected_job_id = _require_name(expected_job_id, "expected_job_id")
        if exit_code is not None and (isinstance(exit_code, bool) or not isinstance(exit_code, int)):
            raise ValueError("exit_code must be an integer or None")
        try:
            result_json = json.dumps(result, separators=(",", ":"))
        except (TypeError, ValueError) as exc:
            raise ValueError("result must be JSON-serializable") from exc

        pg_pool = await self._ensure_pool()
        async with pg_pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(_GET_LEASE_FOR_UPDATE_SQL, task_id)
            if row is None:
                existing = await conn.fetchrow(_GET_OUTCOME_SQL, task_id)
                if existing is not None and existing["status"] == status:
                    return TaskOutcome(
                        task_id=existing["task_id"],
                        pool=existing["pool"],
                        job_id=existing["job_id"],
                        status=existing["status"],
                        exit_code=existing["exit_code"],
                        result=existing["result_json"],
                        reported_at=existing.get("reported_at"),
                    )
                raise LeaseNotFoundError(f"no active lease for task {task_id!r}")
            lease = _lease_from_row(row)
            if lease.lease_token != lease_token:
                raise LeaseConflictError("lease token mismatch")
            if expected_job_id is not None and lease.job_id != expected_job_id:
                raise LeaseConflictError(
                    f"job mismatch: expected {expected_job_id!r}, lease has {lease.job_id!r}"
                )

            await conn.execute(
                _UPSERT_OUTCOME_SQL,
                task_id,
                lease.pool,
                lease.job_id,
                status,
                exit_code,
                result_json,
            )
            deleted = await conn.execute(_DELETE_LEASE_SQL, task_id, lease_token)
            if deleted != "DELETE 1":
                raise LeaseConflictError("lease changed before terminal release")
            outcome_row = await conn.fetchrow(_GET_OUTCOME_SQL, task_id)
            if outcome_row is None:  # pragma: no cover - impossible after upsert
                raise FleetStateError("terminal outcome disappeared after upsert")
            return TaskOutcome(
                task_id=outcome_row["task_id"],
                pool=outcome_row["pool"],
                job_id=outcome_row["job_id"],
                status=outcome_row["status"],
                exit_code=outcome_row["exit_code"],
                result=outcome_row["result_json"],
                reported_at=outcome_row.get("reported_at"),
            )

    async def get_lease(self, task_id: str) -> WorkerLease | None:
        task_id = _require_name(task_id, "task_id")
        pg_pool = await self._ensure_pool()
        async with pg_pool.acquire() as conn:
            row = await conn.fetchrow(_GET_LEASE_SQL, task_id)
        return _lease_from_row(row) if row is not None else None

    async def get_lease_by_job(self, job_id: str) -> WorkerLease | None:
        """Return the active lease bound to a gateway job, if any."""
        job_id = _require_name(job_id, "job_id")
        pg_pool = await self._ensure_pool()
        async with pg_pool.acquire() as conn:
            row = await conn.fetchrow(_GET_LEASE_BY_JOB_SQL, job_id)
        return _lease_from_row(row) if row is not None else None

    async def list_bound_leases(self, pool_name: str) -> list[WorkerLease]:
        """Return every active lease in ``pool_name`` bound to a gateway job.

        This is the reconciliation sweep surface: a coordinator enumerates
        only its own pool's bound leases, verifies each against authoritative
        Gateway terminal state, and only then releases terminal ones via
        ``complete_task``. Scoping by pool prevents one pool's coordinator
        from reconciling another pool's leases. Rows are returned as-is with
        no age-based judgment.
        """
        pool_name = _require_name(pool_name, "pool_name")
        pg_pool = await self._ensure_pool()
        async with pg_pool.acquire() as conn:
            rows = await conn.fetch(_GET_BOUND_LEASES_SQL, pool_name)
        return [_lease_from_row(row) for row in rows]

    async def list_unbound_leases(self, pool_name: str) -> list[WorkerLease]:
        """Return every active lease in ``pool_name`` with no bound job.

        The unbound sweep uses this surface and then applies the submission
        state guard before releasing anything: only ``never_attempted`` rows
        (never dispatched, never failed) may be reclaimed.
        """
        pool_name = _require_name(pool_name, "pool_name")
        pg_pool = await self._ensure_pool()
        async with pg_pool.acquire() as conn:
            rows = await conn.fetch(_GET_UNBOUND_LEASES_SQL, pool_name)
        return [_lease_from_row(row) for row in rows]

    async def mark_submit_attempted(
        self, *, task_id: str, lease_token: str
    ) -> WorkerLease:
        """Atomically transition an unbound ``never_attempted`` lease to
        ``attempted`` immediately before the first gateway dispatch.

        This is the fail-closed safety gate: if the row no longer matches
        (e.g. an unbound sweep reclaimed the lease concurrently) the UPDATE
        matches zero rows and we raise, so the gateway is never called with a
        lost race.
        """
        task_id = _require_name(task_id, "task_id")
        lease_token = _require_name(lease_token, "lease_token")
        pg_pool = await self._ensure_pool()
        async with pg_pool.acquire() as conn:
            row = await conn.fetchrow(_MARK_SUBMIT_ATTEMPTED_SQL, task_id, lease_token)
        if row is None:
            raise LeaseNotFoundError("lease not found or token mismatch")
        return _lease_from_row(row)

    async def release_never_dispatched(
        self, *, task_id: str, lease_token: str
    ) -> bool:
        """Reclaim a proven never-dispatched lease with a durable tombstone.

        Only a fresh ``never_attempted`` unbound lease is reclaimable;
        ``legacy_unknown`` and ``attempted`` rows remain untouched. The exact
        lease token is tombstoned atomically before deletion, so a response-lost
        retry can prove the same lease was already reclaimed without making the
        task itself terminal or blocking a later safe re-admission.
        """
        task_id = _require_name(task_id, "task_id")
        lease_token = _require_name(lease_token, "lease_token")
        pg_pool = await self._ensure_pool()
        async with pg_pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(_GET_LEASE_FOR_UPDATE_SQL, task_id)
            if row is None:
                tombstone = await conn.fetchrow(_GET_LEASE_TOMBSTONE_SQL, lease_token)
                return bool(
                    tombstone is not None
                    and tombstone["task_id"] == task_id
                    and tombstone["submit_state"] == NEVER_ATTEMPTED
                    and tombstone["reason"] == "never_dispatched_reclaimed"
                )

            lease = _lease_from_row(row)
            if (
                lease.lease_token != lease_token
                or lease.job_id is not None
                or lease.submit_state != NEVER_ATTEMPTED
            ):
                return False

            existing_tombstone = await conn.fetchrow(_GET_LEASE_TOMBSTONE_SQL, lease_token)
            if existing_tombstone is not None:
                raise LeaseConflictError("active lease token is already tombstoned")
            inserted = await conn.fetchrow(
                _INSERT_LEASE_TOMBSTONE_SQL,
                lease_token,
                task_id,
                lease.pool,
                lease.submit_state,
                "never_dispatched_reclaimed",
            )
            if inserted is None:
                raise LeaseConflictError("lease tombstone changed during reclaim")
            deleted = await conn.execute(_RELEASE_NEVER_DISPATCHED_SQL, task_id, lease_token)
            if deleted != "DELETE 1":
                raise LeaseConflictError("lease changed before never-dispatched reclaim")
            return True

    async def reconcile_unbound_after_execution_plane_replacement(
        self,
        *,
        task_id: str,
        lease_token: str,
        expected_submit_state: str,
        gateway_started_at: datetime,
        executor_started_at: datetime,
        mcp_started_at: datetime,
        observed_at: datetime,
        gateway_generation: str,
        executor_generation: str,
        mcp_generation: str,
        quiescence_seconds: int = MIN_GENERATION_RECONCILIATION_QUIESCENCE_SECONDS,
    ) -> TaskOutcome | None:
        """Terminalize an unresolved historical lease from generation evidence.

        This is deliberately NOT an age-based stale reaper. The caller must have
        already failed to resolve an exact durable Gateway submission. We then
        require the lease's last activity to predate replacement of both the
        Gateway and dedicated executor, plus the current MCP coordinator
        generation. The caller is responsible for proving an authoritative
        submission resolver clean miss across both durable storage and current
        Gateway process memory before invoking this path. ``quiescence_seconds``
        remains available as an optional additional operator barrier.

        The exact lease token and submission state are revalidated while the row
        is locked. Successful reconciliation atomically records an ``ambiguous``
        tombstone before deleting the capacity lease; a bound/live/changed row is
        never released.
        """
        task_id = _require_name(task_id, "task_id")
        lease_token = _require_name(lease_token, "lease_token")
        expected_submit_state = _require_name(expected_submit_state, "expected_submit_state")
        if expected_submit_state not in {ATTEMPTED, LEGACY_UNKNOWN}:
            raise ValueError("expected_submit_state must be attempted or legacy_unknown")
        gateway_started_at = _require_aware_datetime(gateway_started_at, "gateway_started_at")
        executor_started_at = _require_aware_datetime(executor_started_at, "executor_started_at")
        mcp_started_at = _require_aware_datetime(mcp_started_at, "mcp_started_at")
        observed_at = _require_aware_datetime(observed_at, "observed_at")
        gateway_generation = _require_name(gateway_generation, "gateway_generation")
        executor_generation = _require_name(executor_generation, "executor_generation")
        mcp_generation = _require_name(mcp_generation, "mcp_generation")
        if (
            isinstance(quiescence_seconds, bool)
            or not isinstance(quiescence_seconds, int)
            or quiescence_seconds < MIN_GENERATION_RECONCILIATION_QUIESCENCE_SECONDS
        ):
            raise ValueError(
                "quiescence_seconds must be at least "
                f"{MIN_GENERATION_RECONCILIATION_QUIESCENCE_SECONDS}"
            )

        pg_pool = await self._ensure_pool()
        async with pg_pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(_GET_LEASE_FOR_UPDATE_SQL, task_id)
            if row is None:
                return None
            lease = _lease_from_row(row)
            if lease.lease_token != lease_token:
                raise LeaseConflictError("lease token mismatch")
            if lease.job_id is not None:
                raise LeaseConflictError("generation reconciliation requires an unbound lease")
            if lease.submit_state != expected_submit_state:
                raise LeaseConflictError(
                    f"submit state changed: expected {expected_submit_state!r}, "
                    f"lease has {lease.submit_state!r}"
                )

            activity = [
                value
                for value in (
                    lease.claimed_at,
                    lease.heartbeat_at,
                    lease.submit_attempted_at,
                )
                if value is not None
            ]
            if not activity:
                return None
            latest_activity = max(activity)
            first_replacement = min(
                gateway_started_at,
                executor_started_at,
                mcp_started_at,
            )
            latest_generation_start = max(
                gateway_started_at,
                executor_started_at,
                mcp_started_at,
            )
            if latest_activity >= first_replacement:
                return None
            if observed_at < latest_generation_start + timedelta(seconds=quiescence_seconds):
                return None

            # A pre-existing terminal outcome is stronger evidence than this
            # historical liveness reconciliation. Never overwrite it with an
            # inferred ambiguous tombstone; leave the anomalous lease in place
            # for explicit supervisor handling instead of destroying evidence.
            existing_outcome = await conn.fetchrow(_GET_OUTCOME_SQL, task_id)
            if existing_outcome is not None:
                return None

            evidence = {
                "liveness_reconciled": True,
                "reason": "execution_plane_replaced_and_submission_unresolved",
                "previous_submit_state": lease.submit_state,
                "lease_token_sha256": hashlib.sha256(lease_token.encode()).hexdigest(),
                "lease_claimed_at": lease.claimed_at.isoformat() if lease.claimed_at else None,
                "lease_heartbeat_at": lease.heartbeat_at.isoformat() if lease.heartbeat_at else None,
                "submit_attempted_at": (
                    lease.submit_attempted_at.isoformat() if lease.submit_attempted_at else None
                ),
                "gateway_started_at": gateway_started_at.isoformat(),
                "executor_started_at": executor_started_at.isoformat(),
                "mcp_started_at": mcp_started_at.isoformat(),
                "observed_at": observed_at.isoformat(),
                "quiescence_seconds": quiescence_seconds,
                "gateway_generation": gateway_generation,
                "executor_generation": executor_generation,
                "mcp_generation": mcp_generation,
            }
            existing_tombstone = await conn.fetchrow(_GET_LEASE_TOMBSTONE_SQL, lease_token)
            if existing_tombstone is not None:
                raise LeaseConflictError("active lease token is already tombstoned")
            tombstone = await conn.fetchrow(
                _INSERT_LEASE_TOMBSTONE_SQL,
                lease_token,
                task_id,
                lease.pool,
                lease.submit_state,
                "execution_plane_replaced_and_submission_unresolved",
            )
            if tombstone is None:
                raise LeaseConflictError("lease tombstone changed during generation reconciliation")
            await conn.execute(
                _UPSERT_OUTCOME_SQL,
                task_id,
                lease.pool,
                None,
                "ambiguous",
                None,
                json.dumps(evidence, separators=(",", ":")),
            )
            deleted = await conn.execute(_DELETE_LEASE_SQL, task_id, lease_token)
            if deleted != "DELETE 1":
                raise LeaseConflictError("lease changed before generation reconciliation")
            outcome_row = await conn.fetchrow(_GET_OUTCOME_SQL, task_id)
            if outcome_row is None:  # pragma: no cover - impossible after upsert
                raise FleetStateError("generation reconciliation outcome disappeared")
            return TaskOutcome(
                task_id=outcome_row["task_id"],
                pool=outcome_row["pool"],
                job_id=outcome_row["job_id"],
                status=outcome_row["status"],
                exit_code=outcome_row["exit_code"],
                result=outcome_row["result_json"],
                reported_at=outcome_row.get("reported_at"),
            )

    async def get_outcome(self, task_id: str) -> TaskOutcome | None:
        """Return a durable terminal outcome without mutating fleet state."""
        task_id = _require_name(task_id, "task_id")
        pg_pool = await self._ensure_pool()
        async with pg_pool.acquire() as conn:
            row = await conn.fetchrow(_GET_OUTCOME_SQL, task_id)
        if row is None:
            return None
        return TaskOutcome(
            task_id=row["task_id"],
            pool=row["pool"],
            job_id=row["job_id"],
            status=row["status"],
            exit_code=row["exit_code"],
            result=row["result_json"],
            reported_at=row.get("reported_at"),
        )

    async def configure_pool(
        self,
        pool_name: str,
        *,
        capacity: int,
        expected_capacity: int | None = None,
    ) -> PoolSnapshot:
        """Create a pool or CAS-change its capacity.

        Blind capacity rewrites are forbidden once the row exists: callers
        changing an established pool must provide its expected current value.
        This prevents one stale coordinator configuration from silently
        overriding the shared admission limit.
        """
        pool_name = _require_name(pool_name, "pool_name")
        capacity = _require_capacity(capacity)
        if expected_capacity is not None:
            expected_capacity = _require_capacity(expected_capacity)

        pg_pool = await self._ensure_pool()
        async with pg_pool.acquire() as conn, conn.transaction():
            inserted = await conn.execute(_POOL_INSERT_SQL, pool_name, capacity)
            row = await conn.fetchrow(_POOL_LOCK_SQL, pool_name)
            if row is None:  # pragma: no cover
                raise FleetStateError(f"pool row disappeared: {pool_name}")
            current = int(row["capacity"])
            created = inserted == "INSERT 0 1"
            if current != capacity:
                if expected_capacity is None or current != expected_capacity:
                    raise PoolCapacityMismatchError(
                        f"pool {pool_name!r} capacity is {current}, expected "
                        f"{expected_capacity!r} before changing to {capacity}"
                    )
                await conn.execute(_POOL_UPDATE_CAPACITY_SQL, pool_name, capacity)
                current = capacity
            elif not created and expected_capacity is not None and current != expected_capacity:
                raise PoolCapacityMismatchError(
                    f"pool {pool_name!r} capacity is {current}, expected {expected_capacity}"
                )
            active = int(await conn.fetchval(_COUNT_LEASES_SQL, pool_name))
            return PoolSnapshot(pool_name, current, active)

    async def get_pool_snapshot(
        self,
        pool_name: str,
        *,
        capacity: int = DEFAULT_POOL_CAPACITY,
    ) -> PoolSnapshot:
        pool_name = _require_name(pool_name, "pool_name")
        capacity = _require_capacity(capacity)
        pg_pool = await self._ensure_pool()
        async with pg_pool.acquire() as conn, conn.transaction():
            await conn.execute(_POOL_INSERT_SQL, pool_name, capacity)
            row = await conn.fetchrow(_POOL_LOCK_SQL, pool_name)
            if row is None:  # pragma: no cover
                raise FleetStateError(f"pool row disappeared: {pool_name}")
            current = int(row["capacity"])
            if current != capacity:
                raise PoolCapacityMismatchError(
                    f"pool {pool_name!r} capacity is {current}, coordinator requested {capacity}"
                )
            active = int(await conn.fetchval(_COUNT_LEASES_SQL, pool_name))
            return PoolSnapshot(pool_name, current, active)


__all__ = [
    "AdmissionResult",
    "ATTEMPTED",
    "DEFAULT_POOL_CAPACITY",
    "FleetState",
    "FleetStateError",
    "LEGACY_UNKNOWN",
    "LeaseConflictError",
    "LeaseNotFoundError",
    "MIN_GENERATION_RECONCILIATION_QUIESCENCE_SECONDS",
    "NEVER_ATTEMPTED",
    "PoolCapacityMismatchError",
    "PoolSnapshot",
    "TaskAlreadyTerminalError",
    "SCHEMA_SQL",
    "TERMINAL_STATUSES",
    "TaskOutcome",
    "WorkerLease",
    "WorkspaceFence",
    "WorkspaceFencedError",
]
