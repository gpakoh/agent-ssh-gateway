"""Single-resource write-ahead journal for linked XLOUD deployment intents.

Use the existing private, persistent audit-volume lock and atomic receipt
writer. The caller must independently authorize and inventory the operation;
this module is NOT a confirmation store or a new Docker dispatcher. An
unresolved record fences *all* later XLOUD attempts, including after restart.
Only cooperating processes sharing the same trusted local journal are fenced.
"""
from __future__ import annotations

import hmac
import json
import math
import os
import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from app.gitea_workflow_dispatch import DispatchRefused, digest, operation_lock, save_receipt
from examples.mcp_server.xloud_deploy_intent import (
    AcceptedObservation,
    LinkedDeployIntent,
    acceptance_expectation,
    load_linked_intent,
)
from examples.mcp_server.xloud_linked_proof import validate_deploy_acceptance

_LOCK = "xloud-linked-deploy-v1"
_LOCK_FILE = digest(_LOCK) + ".lock"
_ATTEMPT = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_SHA = re.compile(r"[0-9a-f]{64}")
_OWNER = re.compile(r"sha256:[0-9a-f]{64}")
_MAX_RECORDS = 512  # No eviction: exhausting capacity requires reviewed maintenance.
_MAX_BYTES = 32768
_FIELDS = {"version", "sequence", "intent", "intent_sha256", "owner", "phase", "acceptance", "hold_reason"}
_ACCEPTANCE_FIELDS = {
    "observation", "stdout_sha256", "reported_committing_pending_sha256",
    "committing_pending_independently_observed", "elapsed_seconds",
}
_HOLD_REASONS = frozenset({"transport_unknown", "cancelled", "invalid_proof", "readback_unknown"})
_RESOURCE_FIELDS = ("daemon_fingerprint", "state_volume", "state_volume_fingerprint", "directory_identity")


class JournalRejected(ValueError):
    """Sanitized, fail-closed storage or state rejection."""


@dataclass(frozen=True, slots=True)
class JournalObservation:
    deployment_attempt_id: str
    intent_sha256: str
    sequence: int
    phase: str
    accepted_lkg_sha256: str | None
    stdout_sha256: str | None
    authorizes_mutation: bool = field(default=False, init=False)


@dataclass(frozen=True, slots=True)
class _Record:
    intent: LinkedDeployIntent
    data: dict[str, Any]

    def view(self) -> JournalObservation:
        proof = self.data["acceptance"]
        return JournalObservation(
            self.intent.deployment_attempt_id, self.intent.intent_sha256,
            self.data["sequence"], self.data["phase"],
            proof["observation"]["accepted_lkg_sha256"] if proof else None,
            proof["stdout_sha256"] if proof else None,
        )


def _matches(value: object, pattern: re.Pattern[str]) -> bool:
    return type(value) is str and pattern.fullmatch(value) is not None


def _within_intent_deadline(intent: LinkedDeployIntent, elapsed: object) -> bool:
    return ((type(elapsed) is int or type(elapsed) is float)
            and intent.stability_seconds <= elapsed <= intent.transport_wait_deadline_seconds
            and math.isfinite(elapsed))


def _invalid() -> JournalRejected:
    return JournalRejected("linked deploy journal is unavailable or invalid")


def _metadata(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_nlink,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _read_record(path: Path) -> _Record:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(fd, "rb") as stream:
            before = os.fstat(stream.fileno())
            if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid()
                    or stat.S_IMODE(before.st_mode) != 0o600 or before.st_nlink != 1
                    or not 0 < before.st_size <= _MAX_BYTES):
                raise _invalid()
            raw = stream.read(_MAX_BYTES + 1)
            if len(raw) != before.st_size or _metadata(os.fstat(stream.fileno())) != _metadata(before):
                raise _invalid()
        if _metadata(path.lstat()) != _metadata(before):
            raise _invalid()
        data = json.loads(raw)
        if (type(data) is not dict or data.keys() != _FIELDS or type(data["version"]) is not int
                or data["version"] != 1 or type(data["sequence"]) is not int
                or not 1 <= data["sequence"] <= _MAX_RECORDS
                or json.dumps(data, sort_keys=True, allow_nan=False).encode() != raw
                or type(data["intent"]) is not str):
            raise _invalid()
        intent = load_linked_intent(data["intent"].encode("ascii"), expected_sha256=data["intent_sha256"],
                                    expected_owner=data["owner"])
        if path.name != intent.deployment_attempt_id + ".json":
            raise _invalid()
        phase, acceptance, reason = data["phase"], data["acceptance"], data["hold_reason"]
        if phase == "accepted":
            if (reason is not None or type(acceptance) is not dict or acceptance.keys() != _ACCEPTANCE_FIELDS
                    or not _matches(acceptance["stdout_sha256"], _SHA)
                    or not _matches(acceptance["reported_committing_pending_sha256"], _SHA)
                    or type(acceptance["committing_pending_independently_observed"]) is not bool
                    or not _within_intent_deadline(intent, acceptance["elapsed_seconds"])
                    or type(acceptance["observation"]) is not dict):
                raise _invalid()
            observed = AcceptedObservation(**acceptance["observation"])
            acceptance_expectation(intent, observed)
            pending = observed.observed_committing_pending_sha256
            if (acceptance["committing_pending_independently_observed"] is not (pending is not None)
                    or (pending is not None and pending != acceptance["reported_committing_pending_sha256"])):
                raise _invalid()
        elif phase == "dispatching":
            if acceptance is not None or reason is not None:
                raise _invalid()
        elif phase == "hold":
            if acceptance is not None or type(reason) is not str or reason not in _HOLD_REASONS:
                raise _invalid()
        else:
            raise _invalid()
        return _Record(intent, data)
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        raise _invalid() from None


def _follows(previous: _Record, intent: LinkedDeployIntent) -> None:
    if previous.data["phase"] != "accepted":
        raise JournalRejected("previous deployment is unresolved; do not redispatch")
    if (previous.view().accepted_lkg_sha256 != intent.prior_lkg_sha256
            or any(getattr(previous.intent, name) != getattr(intent, name) for name in _RESOURCE_FIELDS)):
        raise JournalRejected("deployment generation or resource lease changed")


class LinkedDeployJournal:
    """Persist exactly one dispatch claim, then observe acceptance or HOLD.

    `root` is a dedicated, already provisioned private audit directory, not
    caller-supplied deployment storage. The trusted owner must retain the
    expected directory identity. No automatic bootstrap, reset or eviction.
    Storage loss or privileged out-of-band modification is outside this local
    journal's integrity model. A claim is not a standalone Docker permit.
    """

    def __init__(self, root: Path, *, expected_root_identity: tuple[int, int]) -> None:
        self._root = root
        self._identity = expected_root_identity

    def _check_root(self) -> None:
        info = self._root.lstat()
        if (not self._root.is_absolute() or not stat.S_ISDIR(info.st_mode)
                or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700
                or (info.st_dev, info.st_ino) != self._identity):
            raise _invalid()

    @contextmanager
    def _locked(self) -> Iterator[None]:
        try:
            self._check_root()
            with operation_lock(self._root, _LOCK):
                self._check_root()
                yield
                self._check_root()
        except DispatchRefused as exc:
            if exc.code == "DISPATCH_BUSY":
                raise JournalRejected("linked deploy journal is busy") from None
            raise _invalid() from None
        except OSError:
            raise _invalid() from None

    def _records(self) -> list[_Record]:
        records: list[_Record] = []
        with os.scandir(self._root) as entries:
            for entry in entries:
                if entry.name == _LOCK_FILE:
                    continue
                if (not entry.name.endswith(".json") or not _matches(entry.name[:-5], _ATTEMPT)
                        or len(records) >= _MAX_RECORDS):
                    raise _invalid()
                records.append(_read_record(self._root / entry.name))
        self._check_root()
        records.sort(key=lambda record: record.data["sequence"])
        actions: set[str] = set()
        previous = None
        for sequence, record in enumerate(records, 1):
            if record.data["sequence"] != sequence or record.intent.confirmation_action_id in actions:
                raise _invalid()
            actions.add(record.intent.confirmation_action_id)
            if previous is not None:
                _follows(previous, record.intent)
            previous = record
        return records

    def _save(self, record: _Record) -> JournalObservation:
        self._check_root()
        path = self._root / (record.intent.deployment_attempt_id + ".json")
        save_receipt(path, record.data)
        if _read_record(path) != record:
            raise _invalid()
        return record.view()

    def claim_dispatch(self, raw: bytes, *, expected_sha256: str, expected_owner: str) -> JournalObservation:
        """Called once after independent authorization, before any Docker mutation."""
        intent = load_linked_intent(raw, expected_sha256=expected_sha256, expected_owner=expected_owner)
        with self._locked():
            records = self._records()
            if any(record.intent.deployment_attempt_id == intent.deployment_attempt_id
                   or record.intent.confirmation_action_id == intent.confirmation_action_id for record in records):
                raise JournalRejected("deployment attempt or confirmation already used; do not redispatch")
            if len(records) >= _MAX_RECORDS:
                raise JournalRejected("linked deploy journal capacity exhausted")
            if records:
                _follows(records[-1], intent)
            return self._save(_Record(intent, {
                "version": 1, "sequence": len(records) + 1, "intent": raw.decode("ascii"),
                "intent_sha256": expected_sha256, "owner": expected_owner,
                "phase": "dispatching", "acceptance": None, "hold_reason": None,
            }))

    def _find(self, attempt: str, expected_sha256: str, expected_owner: str) -> _Record | None:
        if not (_matches(attempt, _ATTEMPT) and _matches(expected_sha256, _SHA) and _matches(expected_owner, _OWNER)):
            raise JournalRejected("invalid deployment journal identity")
        for record in self._records():
            if record.intent.deployment_attempt_id == attempt:
                if (not hmac.compare_digest(record.intent.intent_sha256, expected_sha256)
                        or not hmac.compare_digest(record.intent.owner_fingerprint, expected_owner)):
                    raise JournalRejected("deployment journal binding mismatch")
                return record
        return None

    def observe(self, attempt: str, *, expected_sha256: str, expected_owner: str) -> JournalObservation | None:
        with self._locked():
            record = self._find(attempt, expected_sha256, expected_owner)
            return record.view() if record else None

    def _dispatching(self, attempt: str, expected_sha256: str, expected_owner: str) -> _Record:
        record = self._find(attempt, expected_sha256, expected_owner)
        if record is None or record.data["phase"] != "dispatching":
            raise JournalRejected("original dispatch is not eligible for this observation")
        return record

    def mark_hold(self, attempt: str, *, expected_sha256: str, expected_owner: str, reason: str) -> JournalObservation:
        if type(reason) is not str or reason not in _HOLD_REASONS:
            raise JournalRejected("invalid deployment hold reason")
        with self._locked():
            record = self._dispatching(attempt, expected_sha256, expected_owner)
            return self._save(_Record(record.intent, {**record.data, "phase": "hold", "hold_reason": reason}))

    def record_acceptance(
        self, attempt: str, *, expected_sha256: str, expected_owner: str,
        observation: AcceptedObservation, stdout: str, exit_code: int, truncated: bool, elapsed_seconds: float,
    ) -> JournalObservation:
        """Persist exact original complete proof and independent readback, never replay."""
        with self._locked():
            record = self._dispatching(attempt, expected_sha256, expected_owner)
            if not _within_intent_deadline(record.intent, elapsed_seconds):
                raise JournalRejected("acceptance outside confirmed transport deadline")
            expected = acceptance_expectation(record.intent, observation)
            proof = validate_deploy_acceptance(stdout, expected=expected, exit_code=exit_code,
                                               truncated=truncated, elapsed_seconds=elapsed_seconds)
            acceptance = {
                "observation": asdict(observation), "stdout_sha256": proof.stdout_sha256,
                "reported_committing_pending_sha256": proof.reported_committing_pending_sha256,
                "committing_pending_independently_observed": proof.committing_pending_independently_observed,
                "elapsed_seconds": elapsed_seconds,
            }
            return self._save(_Record(record.intent, {**record.data, "phase": "accepted", "acceptance": acceptance}))
