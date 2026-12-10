"""Caller-bound, opt-in receipt for verified Git push.

The journal records observations, never authorizes a new mutation. The
same key is single-use, even after cancellation or a process restart.
Only the trusted server's existing private audit volume is used.
"""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import os
import re
import stat
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from app.gitea_operation_lock_observation import observe_operation_lock
from app.gitea_push_diagnostics import safe_transport_failure
from app.gitea_workflow_dispatch import (
    HASH,
    KEY,
    SHA,
    DispatchRefused,
    digest,
    operation_lock,
    save_receipt,
)

_MAX_BYTES = 8192
_AUDIT_ID = re.compile(r"[0-9a-f]{32}\Z")
_CODE = re.compile(r"[A-Z][A-Z0-9_]{0,79}\Z")
_OUTCOMES = {"completed", "completed_after_ambiguous_response", "already_published"}
_FIELDS = {
    "version", "actor", "contract_sha256", "expected_head_sha", "phase",
    "audit_intent_id", "terminal",
}
_TERMINAL_FIELDS = {
    "ok", "error_code", "outcome", "remote_observed_sha",
    "mutation_started", "mutation_occurred", "audit_outcome_persisted",
}


class PushJournalError(ValueError):
    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.details = details or {}


def _unavailable() -> PushJournalError:
    return PushJournalError("RECEIPT_UNAVAILABLE", "Verified push journal is unavailable")


def _private_directory(root: Path) -> None:
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise _unavailable()


def _valid_optional_bool(value: Any) -> bool:
    return value is None or type(value) is bool


def _read(root: Path, key: str) -> dict[str, Any] | None:
    """Atomically replaced private records; absent is only a local observation."""
    try:
        _private_directory(root)
        fd = os.open(
            root / (digest(key) + ".json"),
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
        )
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _unavailable() from exc
    try:
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_nlink != 1
                or info.st_mode & 0o077
                or info.st_size > _MAX_BYTES
            ):
                raise _unavailable()
            raw = stream.read(_MAX_BYTES + 1)
        record = json.loads(raw)
        if (
            len(raw) > _MAX_BYTES
            or not isinstance(record, dict)
            or set(record) != _FIELDS
            or type(record["version"]) is not int
            or record["version"] != 1
            or not all(
                isinstance(record[k], str) and HASH.fullmatch(record[k])
                for k in ("actor", "contract_sha256")
            )
            or not isinstance(record["expected_head_sha"], str)
            or not SHA.fullmatch(record["expected_head_sha"])
            or record["phase"] not in {"started", "dispatching", "terminal"}
            or (
                record["audit_intent_id"] is not None
                and (
                    not isinstance(record["audit_intent_id"], str)
                    or not _AUDIT_ID.fullmatch(record["audit_intent_id"])
                )
            )
            or (record["phase"] == "dispatching" and record["audit_intent_id"] is None)
            or (record["phase"] == "started" and record["audit_intent_id"] is not None)
        ):
            raise _unavailable()
        terminal = record["terminal"]
        if record["phase"] == "terminal":
            if (
                not isinstance(terminal, dict)
                or set(terminal) not in (_TERMINAL_FIELDS, _TERMINAL_FIELDS | {"transport_failure"})
                or (
                    "transport_failure" in terminal
                    and (
                        safe_transport_failure(terminal["transport_failure"]) is None
                        or terminal["ok"] is not False
                        or terminal["error_code"] != "MUTATION_OUTCOME_UNKNOWN"
                        or terminal["mutation_started"] is not True
                        or terminal["mutation_occurred"] is not None
                    )
                )
                or type(terminal["ok"]) is not bool
                or (
                    terminal["error_code"] is not None
                    and (
                        not isinstance(terminal["error_code"], str)
                        or not _CODE.fullmatch(terminal["error_code"])
                    )
                )
                or terminal["outcome"] not in _OUTCOMES | {None}
                or terminal["remote_observed_sha"] not in {None, record["expected_head_sha"]}
                or not all(
                    _valid_optional_bool(terminal[k])
                    for k in ("mutation_started", "mutation_occurred", "audit_outcome_persisted")
                )
            ):
                raise _unavailable()
        elif terminal is not None:
            raise _unavailable()
        return record
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise _unavailable() from exc


def _file_identity(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev, info.st_ino, info.st_mode, info.st_uid,
        info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
    )


def _safe_evidence_file(info: os.stat_result) -> bool:
    return (
        stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
        and info.st_nlink == 1 and not info.st_mode & 0o077
    )


def _pre_dispatch_snapshot(
    root: Path, key: str, old: dict[str, Any],
) -> dict[str, Any]:
    """Observe only an already authenticated, exact started receipt.

    Take the existing writer lock, never create it. Anchor both reads to
    one directory descriptor; recheck all identities before releasing the
    lock. This does not attest historical continuity or remote nonmutation.
    """
    unavailable = {
        "state": "unavailable", "authorizes_mutation": False, "replay_allowed": False,
    }
    directory_fd: int | None = None
    lock_fd: int | None = None
    receipt_fd: int | None = None
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        directory_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        directory = os.fstat(directory_fd)
        if directory.st_uid != os.getuid() or directory.st_mode & 0o077:
            return unavailable
        name = digest(key)
        lock_name, receipt_name = name + ".lock", name + ".json"
        lock_fd = os.open(lock_name, flags, dir_fd=directory_fd)
        lock = os.fstat(lock_fd)
        if not _safe_evidence_file(lock):
            return unavailable
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        receipt_fd = os.open(receipt_name, flags, dir_fd=directory_fd)
        receipt = os.fstat(receipt_fd)
        if not _safe_evidence_file(receipt) or receipt.st_size > _MAX_BYTES:
            return unavailable
        # A regular-file read may be short; keep the original hard bound.
        raw = bytearray()
        while len(raw) <= _MAX_BYTES:
            chunk = os.read(receipt_fd, _MAX_BYTES + 1 - len(raw))
            if not chunk:
                break
            raw.extend(chunk)
        if len(raw) != receipt.st_size:
            return unavailable
        # Compare canonical JSON rather than Python dict equality (True == 1).
        # The original record has already passed _read and _binding.
        if json.dumps(json.loads(raw), sort_keys=True, allow_nan=False) != json.dumps(
            old, sort_keys=True, allow_nan=False,
        ):
            return unavailable
        if any((
            _file_identity(os.fstat(receipt_fd)) != _file_identity(receipt),
            _file_identity(os.stat(receipt_name, dir_fd=directory_fd, follow_symlinks=False))
            != _file_identity(receipt),
            _file_identity(os.stat(lock_name, dir_fd=directory_fd, follow_symlinks=False))
            != _file_identity(lock),
            _file_identity(os.fstat(lock_fd)) != _file_identity(lock),
            _file_identity(root.lstat()) != _file_identity(directory),
        )):
            return unavailable
        # Decimal strings survive JSON/JavaScript round trips without losing
        # precision (nanosecond timestamps exceed the safe integer range).
        return {
            "state": "locked_started_snapshot",
            "contract_sha256": old["contract_sha256"],
            "expected_head_sha": old["expected_head_sha"],
            "receipt_sha256": hashlib.sha256(raw).hexdigest(),
            "receipt_inode": str(receipt.st_ino),
            "receipt_ctime_ns": str(receipt.st_ctime_ns),
            "lock_inode": str(lock.st_ino),
            "lock_ctime_ns": str(lock.st_ctime_ns),
            "journal_inode": str(directory.st_ino),
            "journal_device": str(directory.st_dev),
            "atomic_with_receipt": True,
            "authorizes_mutation": False,
            "replay_allowed": False,
            "current_remote_state_verified": False,
        }
    except (OSError, ValueError, TypeError):
        return unavailable
    finally:
        for fd in (receipt_fd, lock_fd, directory_fd):
            if fd is not None:
                os.close(fd)


def _binding(record: dict[str, Any], actor: str, contract_sha: str) -> None:
    if record["actor"] != actor:
        raise PushJournalError("AUTH_ERROR", "Verified push operation belongs to another caller")
    if record["contract_sha256"] != contract_sha:
        raise PushJournalError("OPERATION_KEY_CONFLICT", "Operation key is bound to another request")


def _view(record: dict[str, Any] | None) -> dict[str, Any]:
    view: dict[str, Any] = {
        "authorizes_mutation": False,
        "replay_allowed": False,
        "current_remote_state_verified": False,
    }
    if record is None:
        return {**view, "state": "not_found"}
    view.update(
        state=record["phase"],
        contract_sha256=record["contract_sha256"],
        expected_head_sha=record["expected_head_sha"],
        audit_intent_id=record["audit_intent_id"],
        terminal_observation=record["phase"] == "terminal",
    )
    if record["terminal"] is not None:
        view.update(record["terminal"])
    return view


def _terminal(result: dict[str, Any], head: str) -> dict[str, Any]:
    """Persist fixed, typed observations only; never raw error or check output."""
    ok = result.get("ok") is True
    error = result.get("error") or {}
    details = (result.get("result") if ok else error.get("details")) or {}
    outcome = details.get("outcome")
    outcome = outcome if isinstance(outcome, str) and outcome in _OUTCOMES else None
    error_code = error.get("code")
    error_code = error_code if isinstance(error_code, str) and _CODE.fullmatch(error_code) else None
    started = details.get("mutation_started")
    if ok and outcome in {"completed", "completed_after_ambiguous_response"}:
        started = True
    transport_failure = safe_transport_failure(details.get("transport_failure"))
    transport_details = (
        {"transport_failure": transport_failure}
        if not ok and error_code == "MUTATION_OUTCOME_UNKNOWN"
        and started is True and details.get("mutation_occurred") is None
        and transport_failure is not None
        else {}
    )
    return {
        **transport_details,
        "ok": ok,
        "error_code": error_code,
        "outcome": outcome,
        "remote_observed_sha": head if details.get("remote_observed_sha") == head else None,
        "mutation_started": started if type(started) is bool else None,
        "mutation_occurred": details.get("mutation_occurred")
        if type(details.get("mutation_occurred")) is bool else None,
        "audit_outcome_persisted": details.get("audit_outcome_persisted")
        if type(details.get("audit_outcome_persisted")) is bool else None,
    }


def _annotate(result: dict[str, Any], persisted: bool) -> dict[str, Any]:
    if result.get("ok") is True:
        result["result"]["operation_receipt_persisted"] = persisted
    else:
        error = result["error"]
        if not isinstance(error.get("details"), dict):
            error["details"] = {}
        error["details"]["operation_receipt_persisted"] = persisted
    return result


async def verified_push_with_receipt(
    *,
    root: Path,
    operation_key: str,
    actor: str,
    contract: list[Any],
    expected_head_sha: str,
    receipt_only: bool,
    invoke: Callable[[Callable[[str], None]], Awaitable[dict[str, Any]]],
) -> dict[str, Any]:
    if not isinstance(operation_key, str) or not KEY.fullmatch(operation_key):
        raise PushJournalError("INVALID_INPUT", "Expected a bounded operation key")
    if not isinstance(actor, str) or not HASH.fullmatch(actor):
        raise PushJournalError("AUTH_ERROR", "Authenticated caller is required")
    if not isinstance(expected_head_sha, str) or not SHA.fullmatch(expected_head_sha):
        raise PushJournalError("INVALID_INPUT", "Expected an exact lowercase head SHA")
    contract_sha = digest(contract)
    if receipt_only:
        old = _read(root, operation_key)
        if old is not None:
            _binding(old, actor, contract_sha)
        view = _view(old)
        if old is not None and old["phase"] != "terminal":
            view["operation_lock_observation"] = {
                "state": observe_operation_lock(root, digest(operation_key)),
                "scope": "local_exclusive_writer_lock_inode",
                "atomic_with_receipt": False,
            }
            if old["phase"] == "started":
                if old["expected_head_sha"] != expected_head_sha:
                    raise _unavailable()
                view["pre_dispatch_evidence"] = _pre_dispatch_snapshot(root, operation_key, old)
        return view

    try:
        with operation_lock(root, operation_key) as path:
            old = _read(root, operation_key)
            if old is not None:
                _binding(old, actor, contract_sha)
                raise PushJournalError(
                    "OPERATION_KEY_ALREADY_USED",
                    "Operation key has already been used; read its receipt, do not replay",
                    {"operation_receipt": _view(old)},
                )
            record: dict[str, Any] = {
                "version": 1,
                "actor": actor,
                "contract_sha256": contract_sha,
                "expected_head_sha": expected_head_sha,
                "phase": "started",
                "audit_intent_id": None,
                "terminal": None,
            }
            # The journal directory itself must survive a crash before the
            # initial record can be relied on as a replay fence.
            parent = os.open(root.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            try:
                os.fsync(parent)
            finally:
                os.close(parent)
            save_receipt(path, record)

            dispatch_attempted = False

            def before_dispatch(audit_id: str) -> None:
                nonlocal dispatch_attempted
                dispatch_attempted = True
                if not _AUDIT_ID.fullmatch(audit_id):
                    raise _unavailable()
                next_record = {**record, "phase": "dispatching", "audit_intent_id": audit_id}
                save_receipt(path, next_record)
                record.update(next_record)

            try:
                result = await invoke(before_dispatch)
            except asyncio.CancelledError:
                # The trusted adapter cannot start its Git mutation before
                # calling before_dispatch synchronously. A cancellation
                # caught here before even attempting that callback is a
                # terminal observation for this invocation only. A crash,
                # failed callback, or post-dispatch cancellation remains
                # uncertain. Never reclassify an older receipt.
                if not dispatch_attempted:
                    terminal = {
                        **record,
                        "phase": "terminal",
                        "terminal": _terminal(
                            {"ok": False, "error": {
                                "code": "CANCELLED_BEFORE_DISPATCH",
                                "details": {
                                    "mutation_started": False,
                                    "mutation_occurred": False,
                                },
                            }},
                            expected_head_sha,
                        ),
                    }
                    try:
                        save_receipt(path, terminal)
                    except Exception:
                        # Preserve cancellation and the replay fence even
                        # when the terminal receipt cannot be persisted.
                        pass
                raise
            details = (
                result.get("result") if result.get("ok") is True
                else (result.get("error") or {}).get("details")
            ) or {}
            audit_id = details.get("audit_intent_id")
            # Even a failure to persist the pre-dispatch phase may have
            # a durable audit intent. Retain its exact ID if available.
            terminal = {
                **record,
                "phase": "terminal",
                "audit_intent_id": record["audit_intent_id"] or (
                    audit_id if isinstance(audit_id, str) and _AUDIT_ID.fullmatch(audit_id) else None
                ),
                "terminal": _terminal(result, expected_head_sha),
            }
            try:
                save_receipt(path, terminal)
            except Exception:
                # Persistence failure cannot reverse or reclassify the
                # already observed remote effect.
                return _annotate(result, False)
            return _annotate(result, True)
    except PushJournalError:
        raise
    except DispatchRefused as exc:
        if exc.code == "DISPATCH_BUSY":
            raise PushJournalError("OPERATION_BUSY", "Operation key is active; read its receipt") from exc
        raise _unavailable() from exc
    except OSError as exc:
        raise _unavailable() from exc
