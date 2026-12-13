"""Central safe serializer for job records.

Every API surface that exposes a job (result, list, wait, dead-letter,
bulk) funnels the record through :func:`serialize_job` so command output
redaction and host-path leakage apply uniformly. JobRecord and Redis
storage keep raw values (audit trail); redaction happens at the API
boundary.
"""

from __future__ import annotations

from typing import Any, TypeGuard

from app.job_manager import TERMINAL_STATES, JobRecord
from app.security import redact_secrets


def _valid_epoch(value: Any) -> TypeGuard[int | float]:
    return type(value) in (int, float) and 0 < value <= 2**53


def _normalize_terminal_snapshot(data: dict[str, Any]) -> None:
    created = data.get("created_at")
    completed = data.get("completed_at")
    # Partial or unknown durable schemas must not fall through to legacy.
    durable = any(k in data for k in ("version", "submission_key", "finished_at"))
    if durable:
        finished = data.get("finished_at")
        valid_schema = (
            type(data.get("version")) is int
            and data["version"] == 1
            and isinstance(data.get("submission_key"), str)
            and bool(data["submission_key"].strip())
        )
        completed = (
            finished if valid_schema and _valid_epoch(finished)
            and (completed is None or (
                _valid_epoch(completed) and completed == finished
            )) else None
        )
    valid_time = (
        _valid_epoch(created) and _valid_epoch(completed) and created <= completed
    )
    raw_progress = data.get("progress", {})
    progress = dict(raw_progress) if isinstance(raw_progress, dict) else {}
    if not valid_time or not isinstance(raw_progress, dict):
        progress["remote_exit_evidence_unproven"] = True
    if not _valid_epoch(created):
        # Keep legacy display compatibility, not authority to archive.
        data["created_at"] = completed if _valid_epoch(completed) else 0.0
    data["completed_at"] = completed if _valid_epoch(completed) else None
    status = data["status"]
    if status in {"completed", "failed"} and (
        type(data.get("exit_code")) is not int or not 0 <= data["exit_code"] <= 255
    ):
        data["exit_code"] = None
        progress["remote_exit_evidence_unproven"] = True
    outcome = data.get("remote_outcome")
    if (
        ("locally_interrupted" in data and data["locally_interrupted"] is not False)
        or (outcome is not None and not (
            outcome == "not_started" and status == "cancelled"
        ))
        or status == "ambiguous"
    ):
        progress["locally_interrupted"] = True
    if outcome == "ambiguous" or status == "ambiguous":
        progress["cancellation_outcome"] = "ambiguous"
    data["progress"] = progress


def serialize_job(
    job: JobRecord | dict,
    *,
    redact: bool,
    include_output: bool = True,
) -> dict[str, Any]:
    """Serialize a job record into a safe public dict.

    ``redact`` applies :func:`redact_secrets` to command/stdout/stderr/
    error_message. ``include_output=False`` drops stdout/stderr entirely —
    the right shape for list endpoints (status/exit_code/timestamps only).

    Accepts a JobRecord or the plain-dict shape stored in Redis (which
    keys the id as ``id`` and the failure reason as ``error``). Shape of
    the input is preserved (extra keys like ``progress`` or
    ``wait_timed_out`` pass through), only the sensitive fields are
    replaced with their redacted form.
    """
    if isinstance(job, JobRecord):
        redact_path_prefix = job.redact_path_prefix
        data = job.to_dict()
    else:
        data = dict(job)
        redact_path_prefix = data.pop("redact_path_prefix", None)
        if "id" in data and "job_id" not in data:
            data["job_id"] = data.pop("id")
        if "error" in data and "error_message" not in data:
            data["error_message"] = data.pop("error")
        if str(data.get("status", "")) in TERMINAL_STATES:
            _normalize_terminal_snapshot(data)
            data.setdefault("session_id", "")
            data.setdefault("command", "")

    def _redact(value: Any) -> Any:
        if not redact or not isinstance(value, str):
            return value
        if redact_path_prefix:
            prefix = redact_path_prefix.rstrip("/")
            if prefix and prefix != "/":
                value = value.replace(f"{prefix}/", "./").replace(prefix, ".")
        return redact_secrets(value)

    out = dict(data)
    if "command" in out:
        out["command"] = _redact(out["command"])
    if "error_message" in out:
        out["error_message"] = _redact(out["error_message"])
    if not include_output:
        out.pop("stdout", None)
        out.pop("stderr", None)
    else:
        if "stdout" in out:
            out["stdout"] = _redact(out["stdout"])
        if "stderr" in out:
            out["stderr"] = _redact(out["stderr"])
    return out
