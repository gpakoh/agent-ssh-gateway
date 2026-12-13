"""Job, bulk, and batch execute routes."""

import asyncio
import json
import os
import time

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse

from app import state as _state
from app.auth_middleware import AuthIdentity, ensure_session_owner, require_scope
from app.exceptions import (
    JobNotFoundError,
    JobSnapshotUnprovenError,
    PermissionDeniedError,
    SubmissionUnavailableError,
)
from app.job_manager import SSE_LISTENER_QUEUE_SIZE, TERMINAL_STATES
from app.job_serializer import serialize_job
from app.metrics import metrics
from app.models import (
    BulkExecuteRequest,
    BulkExecuteResponse,
    BulkExecuteResult,
    JobListResponse,
    JobResultResponse,
    JobRunRequest,
    JobRunResponse,
    JobStatusResponse,
)
from app.output_redaction import should_redact_command_output
from app.rbac import job_visible_to
from app.security import rate_limit_mutation, redact_secrets
from app.services.command_gate import (
    evaluate_with_access_gate,
    record_allowed,
    resolve_effective_profile,
)
from app.ssh_manager import ExecutionError
from app.state import _err

router = APIRouter(tags=["jobs"])

_GATEWAY_WORKERS = os.environ.get("GATEWAY_WORKERS", "1")


@router.post("/api/jobs/run", response_model=JobRunResponse)
@rate_limit_mutation(20, "minute")
async def jobs_run(
    req: JobRunRequest,
    request: Request,
    _identity: AuthIdentity = Depends(require_scope("jobs:run")),
):
    """Start a background job on an SSH session."""
    session = await _state.manager.get_session(req.session_id)
    if not session:
        raise HTTPException(
            status_code=404, detail=_err(404, f"Session {req.session_id} not found")
        )
    ensure_session_owner(session, _identity)

    # Access control + command policy gate (single implementation, see services)
    gate = evaluate_with_access_gate(
        request,
        _identity,
        req.command,
        route="POST /api/jobs/run",
    )

    # Structured audit event
    from app.audit import emit_command_policy_decision as _emit_jobs
    source_ip = request.client.host if request.client else "unknown"
    _emit_jobs(
        event_logger=_state.event_audit_logger,
        command=req.command,
        session_id=req.session_id,
        effective_profile=gate.effective_profile,
        decision_allowed=gate.allowed,
        decision_reason=gate.reason,
        command_root=gate.command_root,
        source_ip=source_ip,
        route="POST /api/jobs/run",
        actor_fingerprint=_identity.fingerprint[:12] if _identity else "",
        request_id=getattr(request.state, "request_id", ""),
    )

    record_allowed(profile=gate.effective_profile, command_root=gate.command_root)
    job_id = await _state.job_manager.create_job(
        session_id=req.session_id,
        command=req.command,
        owner_id=_identity.fingerprint,
        timeout=req.timeout,
    )
    return JobRunResponse(job_id=job_id)


async def _get_owned_job(job_id: str, identity: AuthIdentity):
    """Fetch a job, enforcing that ``identity`` is allowed to see it.

    Raises 404 if the job doesn't exist, 403 if it belongs to a different
    owner (master/admin bypass this check, matching session ownership).
    """
    job = await _state.job_manager.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=_err(404, f"Job {job_id} not found"))
    if not job_visible_to(job, identity):
        raise HTTPException(status_code=403, detail=_err(403, "Job belongs to a different owner"))
    return job


def _snapshot_matches_job(snapshot: object, job_id: str) -> bool:
    """Bind the retained record, not just its storage key, to the requested job."""
    return (
        isinstance(snapshot, dict)
        and any(key in snapshot for key in ("id", "job_id"))
        and all(
            isinstance(snapshot[key], str) and snapshot[key] == job_id
            for key in ("id", "job_id")
            if key in snapshot
        )
    )


async def _get_owned_job_or_redis(job_id: str, identity: AuthIdentity):
    """Fetch an owned job, falling back to the Redis terminal snapshot.

    JobManager drops finished jobs from memory after its retention window,
    but the same terminal job was mirrored to Redis by
    ``RedisJobQueue.save_terminal_job`` (keyed ``id``/``error`` in legacy
    rows). Keep status/result/wait queryable from that snapshot with the
    same ownership and redaction semantics as in-memory jobs. Only terminal
    snapshots are honored -- a running or missing Redis job must never
    surface as finished state. A malformed record or failed backend read
    is distinct from a missing key and must not imply job absence.
    """
    job = await _state.job_manager.get_job(job_id)
    if job is None and _state.redis_queue is not None:
        try:
            snapshot = await _state.redis_queue.get_job(job_id)
        except JobSnapshotUnprovenError:
            raise HTTPException(
                status_code=409,
                detail=_err(
                    409,
                    "Retained job snapshot cannot be decoded",
                    code="JOB_SNAPSHOT_UNPROVEN",
                    retryable=False,
                    hint="Preserve the original job identity and inspect its retained record.",
                ),
            ) from None
        except Exception:
            # A failed read is not proof of absence. Never expose backend
            # exception text (it may contain sensitive transport details).
            raise HTTPException(
                status_code=503,
                detail=_err(
                    503,
                    "Retained job snapshot is unavailable",
                    code="JOB_SNAPSHOT_UNAVAILABLE",
                    retryable=True,
                    hint="Retry the read of the same job; do not submit a replacement.",
                ),
            ) from None
        if snapshot is not None:
            # A retained row is not authoritative merely because the Redis key
            # matches. Legacy and durable identity aliases must agree exactly.
            if not _snapshot_matches_job(snapshot, job_id):
                # Corrupt evidence is not absence: do not advertise JOB_NOT_FOUND
                # or permit a caller to infer that a replacement is safe.
                raise HTTPException(
                    status_code=409,
                    detail=_err(
                        409,
                        "Retained job snapshot identity cannot be verified",
                        code="JOB_SNAPSHOT_UNPROVEN",
                        retryable=False,
                        hint="Preserve the original job identity and inspect its retained record.",
                    ),
                )
            if str(snapshot.get("status", "")) in TERMINAL_STATES:
                job = snapshot
    if not job:
        raise HTTPException(status_code=404, detail=_err(404, f"Job {job_id} not found"))
    if not job_visible_to(job, identity):
        raise HTTPException(status_code=403, detail=_err(403, "Job belongs to a different owner"))
    return job


@router.get("/api/jobs/submissions/resolve")
async def jobs_resolve_submission(
    submission_key: str = Query(min_length=1, max_length=512),
    _identity: AuthIdentity = Depends(require_scope("jobs:read")),
    family: bool = Query(default=False),
):
    """Resolve durable submission identity for trusted fleet recovery.

    Exact mode resolves one opaque idempotent submission key. Master-key callers
    may additionally request family mode for the strict historical
    ``task:...:attempt:<32-lowercase-hex>`` family when neither the control-plane
    binding nor persistent worker attempt hint survived. Family mode performs no
    mutation, accepts exactly one retained member, and fails closed on malformed
    or ambiguous state. Normal ownership and authoritative job-state checks still
    apply before a job id is disclosed.
    """
    family_mode = family is True
    if family_mode and _identity.token_type != "master":
        raise HTTPException(
            status_code=403,
            detail=_err(
                403,
                "Attempt-family recovery requires the master API key",
                code="MASTER_KEY_REQUIRED",
                retryable=False,
            ),
        )
    if _state.redis_queue is None or _state.redis_queue._redis is None:
        raise HTTPException(
            status_code=503,
            detail=_err(
                503,
                "Durable submission backend is unavailable",
                code="SUBMISSION_BACKEND_UNAVAILABLE",
                retryable=True,
            ),
        )
    try:
        if family_mode:
            redis_claim = await _state.redis_queue.resolve_submission_family_claim(
                submission_key
            )
        else:
            redis_claim = await _state.redis_queue.resolve_submission_claim(submission_key)
        memory_claim = await _state.job_manager.resolve_submission_claim_in_memory(
            submission_key,
            family=family_mode,
        )
    except SubmissionUnavailableError:
        raise HTTPException(
            status_code=503,
            detail=_err(
                503,
                "Durable submission backend is unavailable or inconsistent",
                code="SUBMISSION_BACKEND_UNAVAILABLE",
                retryable=True,
            ),
        ) from None
    if redis_claim is not None and memory_claim is not None and redis_claim != memory_claim:
        raise HTTPException(
            status_code=503,
            detail=_err(
                503,
                "Durable submission identity disagrees between Redis and active Gateway memory",
                code="SUBMISSION_BACKEND_UNAVAILABLE",
                retryable=True,
            ),
        )
    claim = redis_claim or memory_claim
    if claim is None:
        raise HTTPException(
            status_code=404,
            detail=_err(
                404,
                "Durable submission not found",
                code="SUBMISSION_NOT_FOUND",
                retryable=False,
            ),
        )
    if not job_visible_to(claim, _identity):
        raise HTTPException(
            status_code=403,
            detail=_err(403, "Job belongs to a different owner"),
        )

    # Binding an unbound fleet lease to a job_id is safety-critical: the fleet
    # immediately starts authoritative status reconciliation and treats a typed
    # JOB_NOT_FOUND as terminal ambiguous.  A retained submission claim alone
    # is therefore insufficient because its envelope may already have expired
    # or been evicted.  Expose the id only while the job is queryable from the
    # current manager, or from a retained terminal Redis snapshot that the
    # normal job-status path can also serve.
    job_id = claim["job_id"]
    live_job = await _state.job_manager.get_job(job_id)
    if live_job is not None:
        if str(getattr(live_job, "owner_id", "")) != claim["owner_id"]:
            raise HTTPException(
                status_code=503,
                detail=_err(
                    503,
                    "Durable submission/job binding is inconsistent",
                    code="SUBMISSION_BACKEND_UNAVAILABLE",
                    retryable=True,
                ),
            )
    else:
        try:
            snapshot = await _state.redis_queue.get_job(job_id)
        except Exception:
            snapshot = None
        if (
            not isinstance(snapshot, dict)
            or not _snapshot_matches_job(snapshot, job_id)
            or str(snapshot.get("status", "")) not in TERMINAL_STATES
            or str(snapshot.get("owner_id", "")) != claim["owner_id"]
        ):
            raise HTTPException(
                status_code=503,
                detail=_err(
                    503,
                    "Durable submission job is not currently authoritative",
                    code="SUBMISSION_JOB_UNVERIFIED",
                    retryable=True,
                ),
            )
    return {"job_id": job_id}


@router.get("/api/jobs/{job_id}/status", response_model=JobStatusResponse)
async def jobs_status(job_id: str, _identity: AuthIdentity = Depends(require_scope("jobs:read"))):
    """Get job status."""
    job = await _get_owned_job_or_redis(job_id, _identity)
    if isinstance(job, dict):
        status = {
            "job_id": job["job_id"] if "job_id" in job else job["id"],
            "status": job.get("status", ""),
            "progress": serialize_job(job, redact=False, include_output=False).get("progress") or {},
            "duration": job.get("duration"),
        }
    else:
        status = await _state.job_manager.get_job_status(job_id)
    return JobStatusResponse(**status)


@router.get("/api/jobs/{job_id}/result", response_model=JobResultResponse)
async def jobs_result(
    job_id: str,
    redact_output: bool | None = Query(
        default=None,
        description="Override command output redaction for this response.",
    ),
    _identity: AuthIdentity = Depends(require_scope("jobs:read")),
):
    """Get full job result."""
    job = await _get_owned_job_or_redis(job_id, _identity)
    result = serialize_job(
        job,
        redact=should_redact_command_output(redact_output),
        include_output=True,
    )
    return JobResultResponse(**result)


@router.get("/api/jobs/queue/stats")
async def jobs_queue_stats(_identity: AuthIdentity = Depends(require_scope("jobs:read"))):
    """Get Redis job queue statistics."""
    if not _state.redis_queue or not _state.redis_queue._redis:
        return {"error": "Redis not available"}

    stats = await _state.redis_queue.get_queue_stats()
    metrics.update_queue_depth(
        pending=stats.get("pending", 0),
        processing=stats.get("processing", 0),
        dead=stats.get("dead_letter", 0),
    )
    return stats


def _serialize_public_job(job, *, redact: bool) -> dict:
    public = serialize_job(job, redact=redact, include_output=True)
    # Retain previously exposed, documented monotonic timing metadata.
    allowed = set(JobResultResponse.model_fields) | {
        "wait_timed_out", "owner_id", "queued_at_mono", "completed_at_mono"
    }
    return {key: value for key, value in public.items() if key in allowed}


@router.get("/api/jobs/queue/dead")
async def jobs_dead_letter(
    limit: int = 100, _identity: AuthIdentity = Depends(require_scope("jobs:read"))
):
    """Get dead letter queue jobs. Non-master/admin callers only see their own."""
    if not _state.redis_queue or not _state.redis_queue._redis:
        return {"error": "Redis not available"}

    jobs = await _state.redis_queue.get_dead_letter_jobs(limit)
    jobs = [
        _serialize_public_job(j, redact=should_redact_command_output(None))
        for j in jobs
        if job_visible_to(j, _identity)
    ]
    return {"jobs": jobs, "count": len(jobs)}


@router.post("/api/bulk/execute", response_model=BulkExecuteResponse)
@rate_limit_mutation(10, "minute")
async def bulk_execute(
    req: BulkExecuteRequest,
    request: Request,
    _identity: AuthIdentity = Depends(require_scope("jobs:run")),
):
    """Execute multiple commands concurrently."""
    session = await _state.manager.get_session(req.session_id)
    if not session:
        raise HTTPException(
            status_code=404, detail=_err(404, f"Session {req.session_id} not found")
        )
    ensure_session_owner(session, _identity)

    for cmd in req.commands:
        evaluate_with_access_gate(
            request,
            _identity,
            cmd,
            route="POST /api/bulk/execute",
        )

    start_time = time.time()
    results = await _state.bulk_ops.execute_batch_commands(
        req.session_id,
        req.commands,
        _state.manager,
        max_concurrency=10,
    )
    for _cmd in req.commands:
        record_allowed(profile=resolve_effective_profile(_identity))

    response_results = []
    successful = 0
    failed = 0

    for result in results:
        is_success = result.get("success", False)
        if is_success:
            successful += 1
        else:
            failed += 1

        redact = should_redact_command_output(None)
        cmd = result.get("item", "")
        stdout = result.get("result", {}).get("stdout", "") if is_success else ""
        stderr = (
            result.get("result", {}).get("stderr", "")
            if is_success
            else result.get("error", "")
        )
        error = result.get("error") if not is_success else None
        if redact:
            cmd = redact_secrets(cmd)
            stdout = redact_secrets(stdout)
            stderr = redact_secrets(stderr)
            error = redact_secrets(error) if isinstance(error, str) else error

        response_results.append(
            BulkExecuteResult(
                command=cmd,
                success=is_success,
                stdout=stdout,
                stderr=stderr,
                exit_code=result.get("result", {}).get("exit_code", -1) if is_success else -1,
                duration=result.get("result", {}).get("duration", 0.0) if is_success else 0.0,
                error=error,
            )
        )

    return BulkExecuteResponse(
        results=response_results,
        total_commands=len(req.commands),
        successful=successful,
        failed=failed,
        total_duration=time.time() - start_time,
    )


@router.get("/api/jobs", response_model=JobListResponse)
async def jobs_list(
    session_id: str | None = None,
    status: str | None = None,
    _identity: AuthIdentity = Depends(require_scope("jobs:read")),
):
    """List background jobs. Non-master/admin callers only see their own jobs."""
    jobs = await _state.job_manager.list_jobs(session_id=session_id, status=status)
    jobs = [j for j in jobs if job_visible_to(j, _identity)]
    return JobListResponse(
        jobs=[
            JobResultResponse(
                **serialize_job(
                    j,
                    redact=should_redact_command_output(None),
                    include_output=False,
                )
            )
            for j in jobs
        ],
        count=len(jobs),
    )


@router.post("/api/jobs/{job_id}/cancel")
async def jobs_cancel(job_id: str, _identity: AuthIdentity = Depends(require_scope("jobs:run"))):
    """Cancel an owned job, without mistaking lost coordinator state for a stop."""
    job = await _get_owned_job_or_redis(job_id, _identity)

    def _unproven_worker_stop() -> HTTPException:
        detail = _err(
            409,
            "Gateway cannot prove that the original remote worker stopped",
            code="JOB_WORKER_TERMINATION_UNPROVEN",
            retryable=False,
            hint=(
                "Inspect the original agent task and remote worker; preserve the job identity. "
                "Do not start a replacement until termination or fencing is proven."
            ),
        )
        detail.update({
            "job_id": job_id,
            "worker_termination_proven": False,
            "replacement_allowed_now": False,
        })
        return HTTPException(status_code=409, detail=detail)

    # After restart/eviction a terminal Redis snapshot can still identify an
    # ambiguous job. No in-process cancellation handle survives; never return
    # a misleading 404 or claim cancellation just because the snapshot exists.
    if isinstance(job, dict):
        if job.get("status") == "ambiguous":
            raise _unproven_worker_stop()
        raise HTTPException(
            status_code=409,
            detail=_err(
                409,
                "The job is already terminal and cannot be cancelled",
                code="JOB_NOT_CANCELLABLE",
                retryable=False,
                hint="Read job_status/job_result for the retained terminal state.",
            ),
        )
    try:
        status = await _state.job_manager.cancel_job(job_id)
    except ExecutionError as exc:
        # Status may have raced to ambiguous after the ownership lookup.
        if job.status == "ambiguous":
            raise _unproven_worker_stop() from None
        raise HTTPException(
            status_code=409,
            detail=_err(
                409,
                str(exc),
                code="JOB_NOT_CANCELLABLE",
                retryable=False,
                hint="The job is already terminal or no longer accepts cancellation; read job_status/job_result for the final state.",
            ),
        ) from None
    return {"status": status, "job_id": job_id}


@router.get("/api/jobs/{job_id}/wait")
async def jobs_wait(
    job_id: str,
    request: Request,
    timeout: float = Query(default=30.0, ge=0.1, le=300.0),
    _identity: AuthIdentity = Depends(require_scope("jobs:read")),
):
    """Long-poll: wait for job completion or timeout."""
    if _GATEWAY_WORKERS != "1":
        return JSONResponse(
            status_code=200,
            content={
                "error": "NOT_SUPPORTED",
                "detail": "Long-poll requires GATEWAY_WORKERS=1",
            },
        )

    job = await _get_owned_job_or_redis(job_id, _identity)
    if isinstance(job, dict):
        result = dict(job)
    else:
        try:
            result = await _state.job_manager.wait_for_completion(
                job_id=job_id,
                identity_sub=_identity.fingerprint,
                timeout_s=timeout,
            )
        except JobNotFoundError:
            raise HTTPException(
                status_code=404,
                detail=_err(404, f"Job {job_id} not found"),
            ) from None
        except PermissionDeniedError:
            raise HTTPException(
                status_code=403,
                detail=_err(403, "Job belongs to a different owner"),
            ) from None

    return _serialize_public_job(result, redact=should_redact_command_output(None))


@router.get("/api/jobs/{job_id}/stream", response_class=StreamingResponse)
@rate_limit_mutation(20, "minute")
async def jobs_stream(
    job_id: str,
    request: Request,
    redact_output: bool | None = Query(
        default=None,
        description="Override command output redaction for this stream.",
    ),
    _identity: AuthIdentity = Depends(require_scope("jobs:read")),
):
    """Stream job output via Server-Sent Events."""
    job = await _get_owned_job(job_id, _identity)

    queue: asyncio.Queue = asyncio.Queue(maxsize=SSE_LISTENER_QUEUE_SIZE)
    job.add_listener(queue)

    async def event_generator():
        try:
            stream_start = time.time()
            MAX_SSE_DURATION = 3600

            yield f"data: {json.dumps({'type': 'status', 'status': job.status})}\n\n"

            if job.stdout:
                data = (
                    redact_secrets(job.stdout)
                    if should_redact_command_output(redact_output)
                    else job.stdout
                )
                yield f"data: {json.dumps({'type': 'stdout', 'data': data})}\n\n"
            if job.stderr:
                data = (
                    redact_secrets(job.stderr)
                    if should_redact_command_output(redact_output)
                    else job.stderr
                )
                yield f"data: {json.dumps({'type': 'stderr', 'data': data})}\n\n"

            while job.status in ("pending", "running", "cancelling"):
                if time.time() - stream_start > MAX_SSE_DURATION:
                    yield f"data: {json.dumps({'type': 'error', 'message': 'Stream timeout'})}\n\n"
                    break
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=1.0)
                    if (
                        should_redact_command_output(redact_output)
                        and event.get("type") in ("stdout", "stderr")
                        and isinstance(event.get("data"), str)
                    ):
                        event["data"] = redact_secrets(event["data"])
                    yield f"data: {json.dumps(event)}\n\n"
                except TimeoutError:
                    yield ":keepalive\n\n"
                    continue

            yield f"data: {json.dumps({'type': 'status', 'status': job.status, 'exit_code': job.exit_code})}\n\n"
        finally:
            job.remove_listener(queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
        },
    )


@router.get("/api/jobs/{job_id}/events", response_class=StreamingResponse)
@rate_limit_mutation(20, "minute")
async def jobs_events(
    job_id: str,
    request: Request,
    redact_output: bool | None = Query(
        default=None,
        description="Override command output redaction for this stream.",
    ),
    _identity: AuthIdentity = Depends(require_scope("jobs:read")),
):
    """Alias for /api/jobs/{job_id}/stream — SSE job progress events."""
    return await jobs_stream(job_id, request, redact_output, _identity)
