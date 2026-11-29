"""Bind same-release qualification CLI arguments to independent intent and proof.

This is not a Docker dispatcher. Its output is only the fixed runner's argument
suffix. The adapter must independently revalidate source paths/bytes, helper
image, daemon, volume and runtime identities and admit the operation before use.
"""
from __future__ import annotations

import re
from pathlib import PurePosixPath

from examples.mcp_server.xloud_deploy_intent import LinkedDeployIntent
from examples.mcp_server.xloud_linked_proof import (
    ProofExpectation,
    ProofMode,
    ProofRejected,
    ReleasePair,
    expected_proof_fields,
)

_STATE_DIR = "/var/lib/xloud-deploy-state"


def _root(value: str) -> PurePosixPath:
    if type(value) is not str or not re.fullmatch(r"/[A-Za-z0-9._ /-]{1,1023}", value):
        raise ProofRejected("invalid qualification root")
    path = PurePosixPath(value)
    if str(path) != value or ".." in path.parts or path.anchor != "/" or path == PurePosixPath("/"):
        raise ProofRejected("noncanonical qualification root")
    return path


def build_same_release_qualification_args(
    *,
    intent: LinkedDeployIntent,
    expected: ProofExpectation,
    candidate_root: str,
    operator_root: str,
) -> tuple[str, ...]:
    """Build fixed CLI arguments for qualification of one persisted release.

    A different future target requires an independently bound source intent and
    is deliberately outside this same-release contract. No argument returned
    here is proof of runtime identity or permission to use the Docker socket.
    """
    if type(intent) is not LinkedDeployIntent:
        raise ProofRejected("invalid qualification intent")
    fields = expected_proof_fields(expected)
    release = ReleasePair(intent.source_revision, intent.site_image_id, intent.intake_image_id)
    if (
        expected.deployment_attempt_id != intent.deployment_attempt_id
        or expected.intent_sha256 != intent.intent_sha256
        or expected.accepted != release
        or expected.target != release
        or expected.accepted_lkg_sha256 == intent.prior_lkg_sha256
        or expected.pending_sha256 == expected.accepted_lkg_sha256
        or (expected.mode is ProofMode.STABILITY and expected.stability_seconds != intent.stability_seconds)
    ):
        raise ProofRejected("qualification differs from persisted release intent")
    source, operator = _root(candidate_root), _root(operator_root)
    if source.is_relative_to(operator) or operator.is_relative_to(source):
        raise ProofRejected("qualification roots overlap")
    args: tuple[str, ...] = (
        "--mode", expected.mode.value,
        "--script", str(source / "deploy-xloud.sh"),
        "--source-root", str(source),
        "--operator-root", str(operator),
        "--env-file", str(operator / ".env"),
        "--state-dir", _STATE_DIR,
        "--site-image", intent.site_image_ref,
        "--intake-image", intent.intake_image_ref,
        "--site-image-id", intent.site_image_id,
        "--intake-image-id", intent.intake_image_id,
        "--source-revision", intent.source_revision,
        "--secret-fingerprint", intent.secret_fingerprint,
        "--stability-seconds", str(intent.stability_seconds),
        "--timeout", str(intent.execution_deadline_seconds),
        "--expected-script-sha256", intent.script_sha256,
        "--expected-deployment-attempt-id", fields["deployment_attempt_id"],
        "--expected-intent-sha256", fields["intent_sha256"],
        "--expected-lkg-sha256", fields["accepted_lkg_sha256"],
        "--expected-accepted-site-ref", intent.site_image_ref,
        "--expected-accepted-intake-ref", intent.intake_image_ref,
        "--expected-accepted-stability-seconds", str(intent.stability_seconds),
        "--expected-pending-sha256", fields.get("pending_sha256", "absent"),
        "--expected-directory-identity", intent.directory_identity,
    )
    if expected.mode is not ProofMode.POSTACCEPTED:
        args += ("--expected-prior-lkg-sha256", intent.prior_lkg_sha256)
    if expected.mode is ProofMode.STABILITY:
        args += (
            "--expected-site-started-at", fields["site_started_at"],
            "--expected-intake-started-at", fields["intake_started_at"],
        )
    return args
