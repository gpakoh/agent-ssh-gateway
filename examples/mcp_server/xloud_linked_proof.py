"""Validate linked XLOUD proofs against independent observations.

This transport-free parser neither dispatches operations nor authorizes cleanup.
The caller must obtain the expectation from a trusted journal/runtime readback,
not from the stdout being validated. A matched proof is not a mutation permit.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum


class ProofMode(StrEnum):
    POSTACCEPTED = "postaccepted-preflight"
    PREFLIGHT = "commit-reconcile-preflight"
    STABILITY = "commit-reconcile-stability"


class ProofRejected(ValueError):
    """Sanitized rejection; never include the untrusted output in the error."""


@dataclass(frozen=True, slots=True)
class ReleasePair:
    revision: str
    site_image_id: str
    intake_image_id: str


@dataclass(frozen=True, slots=True)
class ProofExpectation:
    mode: ProofMode
    deployment_attempt_id: str
    intent_sha256: str
    accepted_lkg_sha256: str
    accepted: ReleasePair
    target: ReleasePair
    site_container_id: str
    intake_container_id: str
    pending_sha256: str | None = None
    stability_seconds: int | None = None
    site_started_at: str | None = None
    intake_started_at: str | None = None


@dataclass(frozen=True, slots=True)
class ValidatedProof:
    mode: ProofMode
    stdout_sha256: str
    authorizes_mutation: bool = field(default=False, init=False)


@dataclass(frozen=True, slots=True)
class DeployAcceptanceExpectation:
    """Trusted dispatch identity plus independently observed post-deploy state.

    A normally accepted rollout deletes its committing pending journal before
    emitting stdout. Its reported hash is only an assertion unless independently
    observed earlier. The caller must not synthesize this expectation from stdout.
    """

    deployment_attempt_id: str
    intent_sha256: str
    accepted_lkg_sha256: str
    release: ReleasePair
    site_container_id: str
    intake_container_id: str
    stability_seconds: int
    pending_absent: bool
    observed_committing_pending_sha256: str | None = None


@dataclass(frozen=True, slots=True)
class ValidatedDeployAcceptance:
    stdout_sha256: str
    reported_committing_pending_sha256: str
    committing_pending_independently_observed: bool
    authorizes_mutation: bool = field(default=False, init=False)


_SHA256 = re.compile(r"[0-9a-f]{64}")
_SHA1 = re.compile(r"[0-9a-f]{40}")
_IMAGE = re.compile(r"sha256:[0-9a-f]{64}")
_ATTEMPT = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_STAMP = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})(?:\.[0-9]{1,9})?Z")


def _require(value: object, pattern: re.Pattern[str]) -> str:
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise ProofRejected("invalid independent identity")
    return value


def _stamp(value: object) -> str:
    stamp = _require(value, _STAMP)
    if stamp.startswith("0001-"):
        raise ProofRejected("invalid process generation")
    # Validate calendar/time while retaining all original nanosecond digits.
    try:
        datetime.fromisoformat(stamp[:19])
    except ValueError:
        raise ProofRejected("invalid process generation") from None
    return stamp


def _pair_fields(pair: ReleasePair, prefix: str) -> dict[str, str]:
    if not isinstance(pair, ReleasePair):
        raise ProofRejected("invalid independent release pair")
    site = _require(pair.site_image_id, _IMAGE)
    intake = _require(pair.intake_image_id, _IMAGE)
    if site == intake:
        raise ProofRejected("release images are not distinct")
    return {
        f"{prefix}_source_revision": _require(pair.revision, _SHA1),
        f"{prefix}_site_image_id": site,
        f"{prefix}_intake_image_id": intake,
    }


def expected_proof_fields(expected: ProofExpectation) -> dict[str, str]:
    """Validate independent proof expectations before dispatch or parsing."""
    if not isinstance(expected, ProofExpectation) or not isinstance(expected.mode, ProofMode):
        raise ProofRejected("invalid proof expectation")
    site = _require(expected.site_container_id, _SHA256)
    intake = _require(expected.intake_container_id, _SHA256)
    if site == intake:
        raise ProofRejected("runtime identities are not distinct")
    fields = {
        "deployment_attempt_id": _require(expected.deployment_attempt_id, _ATTEMPT),
        "intent_sha256": _require(expected.intent_sha256, _SHA256),
        "accepted_lkg_sha256": _require(expected.accepted_lkg_sha256, _SHA256),
        "accepted_site_container_id": site,
        "accepted_intake_container_id": intake,
        **_pair_fields(expected.accepted, "accepted"),
        **_pair_fields(expected.target, "target"),
    }
    if expected.mode is ProofMode.POSTACCEPTED:
        if expected.pending_sha256 is not None:
            raise ProofRejected("unexpected pending expectation")
        fields["status"] = "postaccepted_preflight_ok"
    else:
        if expected.accepted != expected.target:
            raise ProofRejected("committing release differs from target")
        fields["pending_sha256"] = _require(expected.pending_sha256, _SHA256)
        fields["status"] = "commit_reconciliation_preflight_ok"
    if expected.mode is ProofMode.STABILITY:
        seconds = expected.stability_seconds
        if type(seconds) is not int or not 90 <= seconds <= 300:
            raise ProofRejected("invalid stability expectation")
        fields.update({
            "status": "commit_reconciliation_stability_ok",
            "scope": "local_stability_and_route_only",
            "stability_seconds": str(seconds),
            "site_started_at": _stamp(expected.site_started_at),
            "intake_started_at": _stamp(expected.intake_started_at),
        })
    else:
        if any(value is not None for value in (
            expected.stability_seconds, expected.site_started_at, expected.intake_started_at
        )):
            raise ProofRejected("unexpected stability expectation")
        fields["scope"] = "local_state_and_image_identity_only"
    return fields


def validate_linked_proof(
    stdout: str,
    *,
    expected: ProofExpectation,
    exit_code: int,
    truncated: bool,
    elapsed_seconds: float,
) -> ValidatedProof:
    """Match exact linked v2 LKG proofs, with transport and elapsed evidence.

    Legacy unlinked stdout is deliberately not accepted. Transport metadata and
    elapsed duration must be measured by the trusted caller, independently of
    stdout. No raw response text is returned or included in errors.
    """
    _validate_transport(exit_code, truncated, elapsed_seconds)
    fields = expected_proof_fields(expected)
    if expected.mode is ProofMode.STABILITY and elapsed_seconds < (expected.stability_seconds or 0):
        raise ProofRejected("stability duration not verified")
    observed = _read_fields(stdout, set(fields))
    if observed != fields:
        raise ProofRejected("proof does not match independent expectation")
    return ValidatedProof(expected.mode, hashlib.sha256(stdout.encode("ascii")).hexdigest())



def _validate_transport(exit_code: int, truncated: bool, elapsed_seconds: float) -> None:
    if type(exit_code) is not int or exit_code != 0 or truncated is not False:
        raise ProofRejected("execution outcome not verified")
    if type(elapsed_seconds) not in (int, float) or not 0 <= elapsed_seconds <= 3600:
        raise ProofRejected("invalid elapsed duration")
    if not math.isfinite(elapsed_seconds):
        raise ProofRejected("invalid elapsed duration")


def _read_fields(stdout: str, keys: set[str]) -> dict[str, str]:
    if not isinstance(stdout, str) or not 0 < len(stdout) <= 4096 or not stdout.isascii():
        raise ProofRejected("invalid proof output")
    if not stdout.endswith("\n") or any(ord(c) < 32 and c != "\n" or ord(c) == 127 for c in stdout):
        raise ProofRejected("invalid proof framing")
    observed: dict[str, str] = {}
    for line in stdout[:-1].split("\n"):
        key, separator, value = line.partition("=")
        if not separator or key not in keys or key in observed or not value:
            raise ProofRejected("unexpected proof field")
        observed[key] = value
    if observed.keys() != keys:
        raise ProofRejected("incomplete proof")
    return observed


def validate_deploy_acceptance(
    stdout: str,
    *,
    expected: DeployAcceptanceExpectation,
    exit_code: int,
    truncated: bool,
    elapsed_seconds: float,
) -> ValidatedDeployAcceptance:
    """Match the linked deploy result, never authorizing another mutation.

    Requires a caller-owned durable dispatch identity, exact post-run LKG
    and runtime observations, and positive evidence of pending absence. The
    caller must supply complete, unmodified stdout and independently measured
    transport metadata. A legacy stdout tail is not admissible evidence.
    """
    _validate_transport(exit_code, truncated, elapsed_seconds)
    if not isinstance(expected, DeployAcceptanceExpectation):
        raise ProofRejected("invalid deployment expectation")
    if expected.pending_absent is not True:
        raise ProofRejected("pending absence not verified")
    seconds = expected.stability_seconds
    if type(seconds) is not int or not 90 <= seconds <= 300 or elapsed_seconds < seconds:
        raise ProofRejected("stability duration not verified")
    site = _require(expected.site_container_id, _SHA256)
    intake = _require(expected.intake_container_id, _SHA256)
    if site == intake:
        raise ProofRejected("runtime identities are not distinct")
    pair = _pair_fields(expected.release, "release")
    fields = {
        "status": "accepted",
        "deployment_attempt_id": _require(expected.deployment_attempt_id, _ATTEMPT),
        "intent_sha256": _require(expected.intent_sha256, _SHA256),
        "accepted_lkg_sha256": _require(expected.accepted_lkg_sha256, _SHA256),
        "source_revision": pair["release_source_revision"],
        "site_image_id": pair["release_site_image_id"],
        "intake_image_id": pair["release_intake_image_id"],
        "site_container_id": site,
        "intake_container_id": intake,
        "stability_seconds": str(seconds),
    }
    observed = _read_fields(stdout, set(fields) | {"committing_pending_sha256"})
    reported = _require(observed.pop("committing_pending_sha256"), _SHA256)
    if observed != fields:
        raise ProofRejected("proof does not match independent expectation")
    independent = expected.observed_committing_pending_sha256
    if independent is not None and reported != _require(independent, _SHA256):
        raise ProofRejected("committing pending digest differs from independent observation")
    return ValidatedDeployAcceptance(
        hashlib.sha256(stdout.encode("ascii")).hexdigest(),
        reported,
        independent is not None,
    )


_QUALIFICATION_FIELDS = frozenset({
    "version", "mode", "scope", "authorizes_mutation", "exit_code", "truncated",
    "elapsed_seconds", "stdout", "stdout_sha256", "directory_identity", "script_sha256",
})
_DIRECTORY_IDENTITY = re.compile(r"(?:0|[1-9][0-9]{0,19}):[1-9][0-9]{0,19}")


def validate_qualification_envelope(
    raw: str,
    *,
    expected: ProofExpectation,
    expected_script_sha256: str,
    expected_directory_identity: str,
    exit_code: int,
    truncated: bool,
    elapsed_seconds: float,
) -> ValidatedProof:
    """Bind the fixed helper's complete JSON output to independent leases.

    The outer exit status, truncation observation and elapsed duration must
    belong to the same invocation and be measured by the caller, not copied
    from the JSON. The inner duration is additionally bounded by the outer
    duration. Neither a matched envelope nor its proof authorizes mutation.
    """
    _validate_transport(exit_code, truncated, elapsed_seconds)
    expected_proof_fields(expected)
    _require(expected_script_sha256, _SHA256)
    _require(expected_directory_identity, _DIRECTORY_IDENTITY)
    if (type(raw) is not str or not 0 < len(raw) <= 16384 or not raw.isascii()
            or not raw.endswith("\n") or raw.count("\n") != 1):
        raise ProofRejected("invalid qualification envelope framing")
    try:
        payload = json.loads(raw)
        # The helper emits exactly one sorted JSON record. Re-encoding rejects
        # duplicate keys, alternative encodings, and non-finite JSON numbers.
        if (type(payload) is not dict or payload.keys() != _QUALIFICATION_FIELDS
                or json.dumps(payload, sort_keys=True, allow_nan=False) + "\n" != raw):
            raise ValueError
    except (ValueError, TypeError, RecursionError, OverflowError):
        raise ProofRejected("invalid qualification envelope") from None
    if (type(payload["version"]) is not int or payload["version"] != 2
            or payload["mode"] != expected.mode.value
            or payload["scope"] != "bounded_linked_qualification_only"
            or payload["authorizes_mutation"] is not False
            or payload["script_sha256"] != expected_script_sha256
            or payload["directory_identity"] != expected_directory_identity):
        raise ProofRejected("qualification envelope differs from independent lease")
    inner_elapsed = payload["elapsed_seconds"]
    _validate_transport(payload["exit_code"], payload["truncated"], inner_elapsed)
    if inner_elapsed > elapsed_seconds:
        raise ProofRejected("qualification duration exceeds outer execution")
    proof = validate_linked_proof(
        payload["stdout"], expected=expected, exit_code=exit_code,
        truncated=truncated, elapsed_seconds=inner_elapsed,
    )
    if proof.stdout_sha256 != payload["stdout_sha256"]:
        raise ProofRejected("qualification proof digest mismatch")
    return proof
