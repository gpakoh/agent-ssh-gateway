"""Exercise the actual recovery Lua scripts, not a handwritten eval model.

The native Redis test starts an isolated, non-persistent instance on a
private Unix socket. It never connects to a configured or live Redis.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
import time
from pathlib import Path

import pytest
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError

from app.redis_queue import RedisJobQueue


async def _exercise_recovery(queue: RedisJobQueue) -> None:
    client = queue._redis
    assert client is not None
    now = time.time()
    corrupt = {
        queue._job_prefix + "bad-json": "{",
        queue._job_prefix + "bad-shape": "null",
        queue._job_prefix + "bad-array": "[]",
        queue._job_prefix + "bad-lease": json.dumps({
            "job_id": "bad-lease", "status": "processing", "lease_expiry": "bad",
        }),
        queue._job_prefix + "bad-cancel": json.dumps({
            "job_id": "bad-cancel", "status": "processing",
            "lease_expiry": True, "cancel_requested": True,
        }),
        queue._submission_prefix + "bad-claim": "{",
        queue._submission_prefix + "wrong-id": '{"job_id":"wrong"}',
        queue._job_prefix + "wrong": '{"job_id":"other","status":"pending"}',
    }
    for key, value in corrupt.items():
        await client.set(key, value)
    wrong_types = (
        queue._job_prefix + "wrong-type-processing",
        queue._job_prefix + "wrong-type-pending",
        queue._submission_prefix + "wrong-type-claim",
    )
    for key in wrong_types:
        await client.rpush(key, "prior evidence")
    await client.set(
        queue._submission_prefix + "wrong-type-pending",
        '{"job_id":"wrong-type-pending"}',
    )
    await client.zadd(queue._processing_key, {
        jid: now - 10
        for jid in (
            "bad-json", "bad-shape", "bad-array", "bad-lease", "bad-cancel",
            "wrong-type-processing",
        )
    })
    for jid, status, cancelled in (
        ("pending", "pending", False),
        ("expired", "processing", False),
        ("cancelled", "processing", True),
        ("active", "processing", False),
    ):
        expiry = now + 60 if jid == "active" else now - 10
        await client.set(queue._job_prefix + jid, json.dumps({
            "job_id": jid, "status": status, "cancel_requested": cancelled,
            "lease_expiry": expiry if status == "processing" else None,
        }))
        await client.set(queue._submission_prefix + jid, json.dumps({"job_id": jid}))
        if status == "processing":
            await client.zadd(queue._processing_key, {jid: expiry})
    assert set(await queue.list_recoverable_durable_jobs()) == {"pending", "expired"}
    assert await queue.reconcile_expired_cancelled_processing() == ["cancelled"]
    reconciled = await queue.recover_durable_job("cancelled")
    assert reconciled is not None
    assert reconciled["status"] == "ambiguous"
    assert reconciled["remote_outcome"] == "ambiguous"
    assert await client.zscore(queue._processing_key, "cancelled") is None
    assert await client.zscore(queue._dead_letter_key, "cancelled") is not None
    assert set(await queue.list_recoverable_durable_jobs()) == {"pending", "expired"}
    assert await queue.recover_durable_job("wrong") is None
    for key, value in corrupt.items():
        assert await client.get(key) == value
    for key in wrong_types:
        assert await client.lrange(key, 0, -1) == ["prior evidence"]
    assert await client.zscore(queue._processing_key, "wrong-type-processing") == now - 10


async def _exercise_claim_validation(queue: RedisJobQueue) -> None:
    client = queue._redis
    assert client is not None
    now = time.time()
    invalid = {
        "bad-json-claim": "{",
        "scalar-claim": "1",
        "wrong-id-claim": '{"job_id":"other","status":"pending"}',
        "unknown-status-claim": '{"job_id":"unknown-status-claim","status":"unknown"}',
        "missing-status-claim": '{"job_id":"missing-status-claim"}',
        "cancel-pending-claim": json.dumps({
            "job_id": "cancel-pending-claim", "status": "pending", "cancel_requested": True,
        }),
    }
    for suffix, expiry in (
        ("missing", None), ("bool", True), ("string", "invalid"),
    ):
        jid = "lease-" + suffix
        invalid[jid] = json.dumps({
            "job_id": jid, "status": "processing", "lease_expiry": expiry,
            "worker_token": "worker",
        })
    for jid, raw in invalid.items():
        key = queue._job_prefix + jid
        await client.set(key, raw)
        assert not await queue.claim_durable_execution(jid, worker_token="worker")
        assert await client.get(key) == raw
        assert await client.get(queue._lease_prefix + jid) is None
        assert await client.zscore(queue._processing_key, jid) is None
    wrong_type = queue._job_prefix + "wrong-type-claim"
    await client.rpush(wrong_type, "evidence")
    assert not await queue.claim_durable_execution("wrong-type-claim", worker_token="worker")
    assert await client.lrange(wrong_type, 0, -1) == ["evidence"]

    for jid, status, expiry in (
        ("claim-pending", "pending", None),
        ("claim-expired", "processing", now - 10),
        ("claim-active", "processing", now + 60),
    ):
        await client.set(queue._job_prefix + jid, json.dumps({
            "job_id": jid, "status": status, "lease_expiry": expiry,
            "worker_token": "old", "cancel_requested": False,
        }))
        assert await queue.claim_durable_execution(jid, worker_token="worker") == (
            jid != "claim-active"
        )
        if jid != "claim-active":
            assert await queue.claim_durable_execution(jid, worker_token="worker")


@pytest.mark.asyncio
async def test_recovery_lua_interpreter():
    import fakeredis.aioredis

    client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    try:
        # Verify the Lua runtime exposes Redis's JSON API before the exercise.
        assert await client.eval("return cjson.decode('{\\\"x\\\":1}').x", 0) == 1
        queue = RedisJobQueue()
        queue._redis = client
        await _exercise_recovery(queue)
        await _exercise_claim_validation(queue)
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_native_redis_recovery_lua():
    executable = shutil.which("redis-server")
    if executable is None:
        pytest.skip("native redis-server executable not installed")
    with tempfile.TemporaryDirectory(prefix="gw-redis-") as directory:
        socket = str(Path(directory) / "redis.sock")
        process = await asyncio.create_subprocess_exec(
            executable, "--port", "0", "--unixsocket", socket,
            "--unixsocketperm", "700", "--save", "", "--appendonly", "no",
            "--dir", directory,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        client = Redis(unix_socket_path=socket, decode_responses=True)
        try:
            for _ in range(200):
                if process.returncode is not None:
                    pytest.fail("isolated Redis exited before readiness")
                try:
                    if await client.ping():
                        break
                except (RedisConnectionError, FileNotFoundError):
                    pass
                await asyncio.sleep(0.05)
            else:
                pytest.fail("isolated Redis did not become ready")
            queue = RedisJobQueue()
            queue._redis = client
            await _exercise_recovery(queue)
            await _exercise_claim_validation(queue)
        finally:
            try:
                await client.aclose()
            finally:
                if process.returncode is None:
                    process.terminate()
                    try:
                        await asyncio.wait_for(process.wait(), timeout=5)
                    except TimeoutError:
                        process.kill()
                        await process.wait()
