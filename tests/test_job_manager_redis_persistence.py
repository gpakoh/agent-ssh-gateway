"""Tests for JobManager <-> RedisJobQueue wiring.

JobManager runs jobs immediately in-process (asyncio task per job) rather
than pulling from RedisJobQueue's pending/processing queue, so the wiring
is one-way: on every terminal transition (completed/failed/denied by
policy), JobManager mirrors the finished job to Redis via
save_terminal_job() so job history/results survive a gateway restart.
This must never affect the in-process job outcome even if Redis is
unavailable or raises.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from app.job_manager import JobManager, JobRecord


def _make_stream(events):
    async def _stream(*args, **kwargs):
        for event in events:
            yield event

    return _stream


def _make_job_manager(execute_stream, redis_queue=None):
    mock_ssh = AsyncMock()
    mock_ssh.execute_stream = execute_stream
    return JobManager(ssh_manager=mock_ssh, max_jobs=10, redis_queue=redis_queue)


class TestJobManagerPersistsToRedis:
    @pytest.mark.asyncio
    async def test_completed_job_calls_save_terminal_job(self):
        redis_queue = AsyncMock()
        stream = _make_stream(
            [("stdout", "hi\n"), ("exit", "0")]
        )
        jm = _make_job_manager(stream, redis_queue=redis_queue)
        job_id = await jm.create_job("s1", "echo hi", owner_id="fp-a")
        job = await jm.get_job(job_id)
        await asyncio.wait_for(job.completed_event.wait(), timeout=5)

        redis_queue.save_terminal_job.assert_awaited_once()
        kwargs = redis_queue.save_terminal_job.call_args.kwargs
        assert kwargs["session_id"] == "s1"
        assert kwargs["command"] == "echo hi"
        assert kwargs["owner_id"] == "fp-a"
        assert kwargs["status"] == "completed"
        assert kwargs["exit_code"] == 0
        assert redis_queue.save_terminal_job.call_args.args[0] == job_id

    @pytest.mark.asyncio
    async def test_failed_job_calls_save_terminal_job(self):
        redis_queue = AsyncMock()
        stream = _make_stream([("stdout", "err\n"), ("exit", "1")])
        jm = _make_job_manager(stream, redis_queue=redis_queue)
        job_id = await jm.create_job("s1", "false", owner_id="fp-a")
        job = await jm.get_job(job_id)
        await asyncio.wait_for(job.completed_event.wait(), timeout=5)

        redis_queue.save_terminal_job.assert_awaited_once()
        assert redis_queue.save_terminal_job.call_args.kwargs["status"] == "failed"

    @pytest.mark.asyncio
    async def test_nonterminal_state_is_never_written_as_terminal_snapshot(self):
        redis_queue = AsyncMock()
        jm = _make_job_manager(_make_stream([]), redis_queue=redis_queue)
        job = JobRecord(
            job_id="j-running",
            session_id="s1",
            command="echo hi",
            owner_id="fp-a",
            status="cancelling",
        )

        await jm._persist_terminal_job(job)

        redis_queue.save_terminal_job.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_force_cleanup_repairs_persistence_for_already_terminal_job(self):
        redis_queue = AsyncMock()
        jm = _make_job_manager(
            _make_stream([("exit", "0")]), redis_queue=redis_queue
        )
        job_id = await jm.create_job("s1", "echo hi", owner_id="fp-a")
        job = await jm.get_job(job_id)
        assert job is not None
        await asyncio.wait_for(job.completed_event.wait(), timeout=5)
        assert job.status == "completed"
        redis_queue.save_terminal_job.assert_awaited_once()

        redis_queue.save_terminal_job.reset_mock()
        assert await jm.force_cleanup() == 1

        redis_queue.save_terminal_job.assert_awaited_once()
        assert redis_queue.save_terminal_job.call_args.args[0] == job_id
        assert redis_queue.save_terminal_job.call_args.kwargs["status"] == "completed"

    @pytest.mark.asyncio
    async def test_no_redis_queue_configured_is_a_noop(self):
        stream = _make_stream([("exit", "0")])
        jm = _make_job_manager(stream, redis_queue=None)
        job_id = await jm.create_job("s1", "echo hi", owner_id="fp-a")
        job = await jm.get_job(job_id)
        await asyncio.wait_for(job.completed_event.wait(), timeout=5)
        # No exception raised — nothing to assert on since there's no mock.

    @pytest.mark.asyncio
    async def test_redis_failure_does_not_break_job_completion(self):
        """A Redis error while persisting must never surface as a job failure."""
        redis_queue = AsyncMock()
        redis_queue.save_terminal_job.side_effect = RuntimeError("redis down")
        stream = _make_stream([("exit", "0")])
        jm = _make_job_manager(stream, redis_queue=redis_queue)
        job_id = await jm.create_job("s1", "echo hi", owner_id="fp-a")
        job = await jm.get_job(job_id)
        await asyncio.wait_for(job.completed_event.wait(), timeout=5)

        assert job.status == "completed"
        redis_queue.save_terminal_job.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_policy_denied_job_calls_save_terminal_job(self, monkeypatch):
        redis_queue = AsyncMock()
        stream = _make_stream([("exit", "0")])
        jm = _make_job_manager(stream, redis_queue=redis_queue)

        from app.command_policy import CommandPolicyDecision

        monkeypatch.setattr(
            "app.job_manager.evaluate_command_policy",
            lambda command, mode, profile: CommandPolicyDecision(
                allowed=False,
                reason="blocked",
                profile=profile,
                mode=mode,
                command_root="rm",
            ),
        )
        job_id = await jm.create_job("s1", "rm -rf /", owner_id="fp-a")
        job = await jm.get_job(job_id)
        await asyncio.wait_for(job.completed_event.wait(), timeout=5)

        redis_queue.save_terminal_job.assert_awaited_once()
        assert redis_queue.save_terminal_job.call_args.kwargs["status"] == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_code", [0, 7])
async def test_nondurable_mirror_retains_original_terminal_evidence(exit_code):
    import fakeredis.aioredis

    from app.job_serializer import serialize_job
    from app.redis_queue import RedisJobQueue

    rq = RedisJobQueue("redis://unused")
    async with fakeredis.aioredis.FakeRedis(decode_responses=True) as backend:
        rq._redis = backend
        jm = _make_job_manager(_make_stream([("exit", str(exit_code))]), rq)
        job_id = await jm.create_job("s1", "echo fixture", owner_id="fp-a")
        job = await jm.get_job(job_id)
        assert job is not None
        await asyncio.wait_for(asyncio.shield(jm._job_tasks[job_id]), timeout=5)
        first = await rq.get_job(job_id)
        assert first is not None
        assert first["created_at"] == job.created_at
        assert first["started_at"] == job.started_at
        assert first["completed_at"] == job.completed_at
        assert first["progress"] == job.progress
        public = serialize_job(first, redact=True)
        assert not public["progress"].get("remote_exit_evidence_unproven")
        assert await jm.force_cleanup() == 1
        second = await rq.get_job(job_id)
        assert second is not None
        for field in ("created_at", "started_at", "completed_at", "progress"):
            assert second[field] == first[field]


@pytest.mark.asyncio
@pytest.mark.parametrize("finish_first", [False, True])
async def test_force_cleanup_never_replaces_durable_envelope(finish_first, monkeypatch):
    import fakeredis.aioredis

    from app.redis_queue import RedisJobQueue

    rq = RedisJobQueue("redis://unused")
    calls = []

    async def stream(*args, **kwargs):
        calls.append(True)
        yield "exit", "0"

    async with fakeredis.aioredis.FakeRedis(decode_responses=True) as backend:
        rq._redis = backend
        jm = _make_job_manager(stream, rq)
        parked = asyncio.Event()
        if not finish_first:
            # Redis reads can yield to the scheduled worker. Explicitly hold
            # the execution boundary before its claim, rather than assuming
            # the pending record survives an arbitrary scheduling turn.
            async def park_before_claim(_job_id):
                parked.set()
                await asyncio.Future()

            monkeypatch.setattr(jm, "_run_job_impl", park_before_claim)
        job_id = await jm.create_job(
            "s1", "echo fixture", owner_id="fp-a", submission_key="fixture-only"
        )
        job = await jm.get_job(job_id)
        assert job is not None
        if finish_first:
            await asyncio.wait_for(asyncio.shield(jm._job_tasks[job_id]), timeout=5)
        else:
            await asyncio.wait_for(parked.wait(), timeout=5)
        assert job.status == ("completed" if finish_first else "pending")
        key = rq._job_prefix + job_id
        before = await backend.get(key)
        assert before is not None
        assert await jm.force_cleanup() == 1
        assert await backend.get(key) == before
        assert job.status == ("completed" if finish_first else "pending")
        assert job.completed_event.is_set() is finish_first
        assert len(calls) == int(finish_first)
        recovered = await rq.recover_durable_job(job_id)
        assert recovered is not None
        assert recovered["version"] == 1
        assert recovered["submission_key"] == "fixture-only"
        assert recovered["status"] == ("completed" if finish_first else "pending")
