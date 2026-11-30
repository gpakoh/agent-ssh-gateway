"""Canonical linked-deploy intent for the existing operation journal boundary.

This is a data contract, not a journal implementation or an admission token.
The adapter must derive identities independently, consume the confirmed action,
and durably claim it before any effect. Loading a matching intent or proof
cannot authorize a new dispatch, reconciliation, or rollback.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from dataclasses import asdict, dataclass, fields

from examples.mcp_server.xloud_linked_proof import DeployAcceptanceExpectation, ReleasePair

_SHA = re.compile(r"[0-9a-f]{64}")
_COMMIT = re.compile(r"[0-9a-f]{40}")
_FINGERPRINT = re.compile(r"sha256:[0-9a-f]{64}")
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_ACTION = re.compile(r"[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}")
_DIRECTORY = re.compile(r"(?:0|[1-9][0-9]{0,19}):[1-9][0-9]{0,19}")
_MAX_INTENT_BYTES = 8192
_SCHEMA = "xloud-linked-deploy-intent-v1"


class IntentRejected(ValueError):
    """Sanitized failure, without raw journal fields or credentials."""


def _check(value: object, pattern: re.Pattern[str]) -> None:
    if type(value) is not str or pattern.fullmatch(value) is None:
        raise IntentRejected("invalid deployment intent identity")


def _encode(value: dict[str, object]) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


@dataclass(frozen=True, slots=True)
class LinkedDeployIntent:
    """Exact scalar-only immutable request to persist before dispatch.

    The digests describe independently inventoried source and runtime resources;
    they are not proof that such inventory was performed. The first version
    deliberately supports only an exact already-protected XLOUD revision.
    """

    deployment_attempt_id: str
    confirmation_action_id: str
    owner_fingerprint: str
    candidate_project: str
    candidate_head_sha: str
    protected_revision: str
    source_revision: str
    script_blob_sha: str
    script_sha256: str
    compose_config_sha256: str
    helper_image_id: str
    daemon_fingerprint: str
    state_volume: str
    state_volume_fingerprint: str
    directory_identity: str
    network_fingerprints_sha256: str
    audit_endpoint_fingerprint: str
    secret_fingerprint: str
    prior_lkg_sha256: str
    prior_topology_fingerprint: str
    site_image_ref: str
    intake_image_ref: str
    site_image_id: str
    intake_image_id: str
    stability_seconds: int
    execution_deadline_seconds: int
    transport_wait_deadline_seconds: int

    def __post_init__(self) -> None:
        _check(self.deployment_attempt_id, _UUID)
        _check(self.confirmation_action_id, _ACTION)
        for value in (self.candidate_head_sha, self.protected_revision, self.source_revision, self.script_blob_sha):
            _check(value, _COMMIT)
        if self.candidate_head_sha != self.protected_revision or self.source_revision != self.protected_revision:
            raise IntentRejected("deployment source is not the exact protected revision")
        for value in (self.script_sha256, self.compose_config_sha256, self.network_fingerprints_sha256):
            _check(value, _SHA)
        for value in (
            self.owner_fingerprint, self.helper_image_id, self.daemon_fingerprint,
            self.state_volume_fingerprint, self.audit_endpoint_fingerprint, self.secret_fingerprint,
            self.prior_topology_fingerprint, self.site_image_id, self.intake_image_id,
        ):
            _check(value, _FINGERPRINT)
        for value in (self.candidate_project, self.state_volume):
            _check(value, _NAME)
        _check(self.directory_identity, _DIRECTORY)
        if self.prior_lkg_sha256 != "absent":
            _check(self.prior_lkg_sha256, _SHA)
        for ref in (self.site_image_ref, self.intake_image_ref):
            _check(ref, _REF)
        if (self.site_image_ref == self.intake_image_ref or self.site_image_id == self.intake_image_id
                or self.site_image_ref == "absent" or self.intake_image_ref == "absent"):
            raise IntentRejected("invalid deployment role pair")
        seconds, execute, transport = self.stability_seconds, self.execution_deadline_seconds, self.transport_wait_deadline_seconds
        if (any(type(value) is not int for value in (seconds, execute, transport))
                or not 90 <= seconds <= 300 or not seconds + 90 <= execute <= 870
                or not execute + 30 <= transport <= 900):
            raise IntentRejected("invalid deployment deadlines")

    def canonical_bytes(self) -> bytes:
        # Fixed repository and purpose prevent cross-protocol digest reuse.
        return _encode({"schema": _SCHEMA, "repository": "gpakoh/xloud", "purpose": "deploy", **asdict(self)})

    @property
    def intent_sha256(self) -> str:
        return hashlib.sha256(self.canonical_bytes()).hexdigest()


def load_linked_intent(raw: bytes, *, expected_sha256: str, expected_owner: str) -> LinkedDeployIntent:
    """Read an exact canonical journal payload using independent hash/owner fences."""
    _check(expected_sha256, _SHA)
    _check(expected_owner, _FINGERPRINT)
    if type(raw) is not bytes or not 0 < len(raw) <= _MAX_INTENT_BYTES:
        raise IntentRejected("invalid deployment intent bytes")
    if not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), expected_sha256):
        raise IntentRejected("deployment intent digest mismatch")
    try:
        payload = json.loads(raw.decode("ascii"))
    except (ValueError, RecursionError):
        raise IntentRejected("invalid deployment intent encoding") from None
    expected_keys = {item.name for item in fields(LinkedDeployIntent)} | {"schema", "repository", "purpose"}
    if (type(payload) is not dict or payload.keys() != expected_keys
            or payload.pop("schema") != _SCHEMA or payload.pop("repository") != "gpakoh/xloud"
            or payload.pop("purpose") != "deploy"):
        raise IntentRejected("invalid deployment intent schema")
    intent = LinkedDeployIntent(**payload)
    # Also rejects duplicate keys, alternative encodings, padding, and noncanonical JSON.
    if intent.canonical_bytes() != raw:
        raise IntentRejected("noncanonical deployment intent")
    if not hmac.compare_digest(intent.owner_fingerprint, expected_owner):
        raise IntentRejected("deployment intent owner mismatch")
    return intent


@dataclass(frozen=True, slots=True)
class AcceptedObservation:
    """Independent post-dispatch observation, never constructed from stdout."""

    deployment_attempt_id: str
    intent_sha256: str
    accepted_lkg_sha256: str
    source_revision: str
    site_image_ref: str
    intake_image_ref: str
    site_image_id: str
    intake_image_id: str
    site_container_id: str
    intake_container_id: str
    stability_seconds: int
    daemon_fingerprint: str
    state_volume_fingerprint: str
    directory_identity: str
    pending_absent: bool
    observed_committing_pending_sha256: str | None = None


def acceptance_expectation(intent: LinkedDeployIntent, observed: AcceptedObservation) -> DeployAcceptanceExpectation:
    """Derive the existing stdout parser's expectation from intent and readback.

    No dispatcher is wired here. In particular, a valid expectation does not
    attest to durable storage, confirmation consumption or exclusive dispatch.
    """
    if type(intent) is not LinkedDeployIntent or type(observed) is not AcceptedObservation:
        raise IntentRejected("invalid deployment observation")
    for field in (
        "deployment_attempt_id", "source_revision", "site_image_ref", "intake_image_ref",
        "site_image_id", "intake_image_id", "stability_seconds", "daemon_fingerprint",
        "state_volume_fingerprint", "directory_identity",
    ):
        if type(getattr(observed, field)) is not type(getattr(intent, field)) or getattr(observed, field) != getattr(intent, field):
            raise IntentRejected("accepted deployment differs from persisted intent")
    if observed.intent_sha256 != intent.intent_sha256:
        raise IntentRejected("accepted deployment intent mismatch")
    for value in (observed.accepted_lkg_sha256, observed.site_container_id, observed.intake_container_id):
        _check(value, _SHA)
    if observed.accepted_lkg_sha256 == intent.prior_lkg_sha256:
        raise IntentRejected("accepted LKG is unchanged")
    if observed.site_container_id == observed.intake_container_id or observed.pending_absent is not True:
        raise IntentRejected("accepted runtime or pending absence not verified")
    if observed.observed_committing_pending_sha256 is not None:
        _check(observed.observed_committing_pending_sha256, _SHA)
    return DeployAcceptanceExpectation(
        deployment_attempt_id=intent.deployment_attempt_id, intent_sha256=intent.intent_sha256,
        accepted_lkg_sha256=observed.accepted_lkg_sha256,
        release=ReleasePair(intent.source_revision, intent.site_image_id, intent.intake_image_id),
        site_container_id=observed.site_container_id, intake_container_id=observed.intake_container_id,
        stability_seconds=intent.stability_seconds, pending_absent=True,
        observed_committing_pending_sha256=observed.observed_committing_pending_sha256,
    )
