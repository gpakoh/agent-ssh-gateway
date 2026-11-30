from __future__ import annotations

import hashlib
import json
from dataclasses import FrozenInstanceError, replace

import pytest

from examples.mcp_server.xloud_deploy_intent import (
    AcceptedObservation,
    IntentRejected,
    LinkedDeployIntent,
    acceptance_expectation,
    load_linked_intent,
)
from examples.mcp_server.xloud_linked_proof import ProofRejected, validate_deploy_acceptance


def fp(char):
    return "sha256:" + char * 64


def intent_values():
    return {
        "deployment_attempt_id": "12345678-1234-4234-9234-123456789abc",
        "confirmation_action_id": "abcdefabcdef4abc8abcdefabcdefabc",
        "owner_fingerprint": fp("1"),
        "candidate_project": "candidate-xloud-release",
        "candidate_head_sha": "a" * 40,
        "protected_revision": "a" * 40,
        "source_revision": "a" * 40,
        "script_blob_sha": "b" * 40,
        "script_sha256": "c" * 64,
        "compose_config_sha256": "d" * 64,
        "helper_image_id": fp("e"),
        "daemon_fingerprint": fp("f"),
        "state_volume": "xloud-deploy-state",
        "state_volume_fingerprint": fp("0"),
        "directory_identity": "123:456",
        "network_fingerprints_sha256": "2" * 64,
        "audit_endpoint_fingerprint": fp("3"),
        "secret_fingerprint": fp("4"),
        "prior_lkg_sha256": "5" * 64,
        "prior_topology_fingerprint": fp("6"),
        "site_image_ref": "registry.example/gpakoh/xloud-site:" + "a" * 40,
        "intake_image_ref": "registry.example/gpakoh/xloud-intake:" + "a" * 40,
        "site_image_id": fp("7"),
        "intake_image_id": fp("8"),
        "stability_seconds": 90,
        "execution_deadline_seconds": 600,
        "transport_wait_deadline_seconds": 660,
    }


def make_intent(**overrides):
    return LinkedDeployIntent(**(intent_values() | overrides))


def make_observation(intent, **overrides):
    data = {
        "deployment_attempt_id": intent.deployment_attempt_id,
        "intent_sha256": intent.intent_sha256,
        "accepted_lkg_sha256": "a" * 64,
        "source_revision": intent.source_revision,
        "site_image_ref": intent.site_image_ref,
        "intake_image_ref": intent.intake_image_ref,
        "site_image_id": intent.site_image_id,
        "intake_image_id": intent.intake_image_id,
        "site_container_id": "b" * 64,
        "intake_container_id": "c" * 64,
        "stability_seconds": intent.stability_seconds,
        "daemon_fingerprint": intent.daemon_fingerprint,
        "state_volume_fingerprint": intent.state_volume_fingerprint,
        "directory_identity": intent.directory_identity,
        "pending_absent": True,
    }
    return AcceptedObservation(**(data | overrides))


def load(raw, *, owner=None, digest=None):
    return load_linked_intent(raw, expected_sha256=hashlib.sha256(raw).hexdigest() if digest is None else digest,
                              expected_owner=make_intent().owner_fingerprint if owner is None else owner)


def test_canonical_bytes_and_hash_roundtrip(tmp_path):
    intent = make_intent()
    payload = dict(intent_values(), schema="xloud-linked-deploy-intent-v1", repository="gpakoh/xloud", purpose="deploy")
    expected = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii")
    assert intent.canonical_bytes() == expected
    assert intent.intent_sha256 == hashlib.sha256(expected).hexdigest()
    assert len(expected) < 8192
    path = tmp_path / "intent.json"
    path.write_bytes(expected)
    assert load_linked_intent(path.read_bytes(), expected_sha256=intent.intent_sha256,
                              expected_owner=intent.owner_fingerprint) == intent
    with pytest.raises(FrozenInstanceError):
        intent.source_revision = "b" * 40


@pytest.mark.parametrize("field,value", [
    ("deployment_attempt_id", "12345678-1234-4234-9234-123456789abd"),
    ("confirmation_action_id", "abcdefabcdef4abc8abcdefabcdefabd"),
    ("owner_fingerprint", fp("9")), ("candidate_project", "candidate-xloud-other"),
    ("script_blob_sha", "c" * 40), ("script_sha256", "e" * 64),
    ("compose_config_sha256", "e" * 64), ("helper_image_id", fp("9")),
    ("daemon_fingerprint", fp("9")), ("state_volume", "xloud-other-state"),
    ("state_volume_fingerprint", fp("9")), ("directory_identity", "123:457"),
    ("network_fingerprints_sha256", "9" * 64), ("audit_endpoint_fingerprint", fp("9")),
    ("secret_fingerprint", fp("9")), ("prior_lkg_sha256", "absent"),
    ("prior_topology_fingerprint", fp("9")), ("site_image_ref", "registry.example/site:other"),
    ("intake_image_ref", "registry.example/intake:other"), ("site_image_id", fp("9")),
    ("intake_image_id", fp("9")), ("stability_seconds", 91),
    ("execution_deadline_seconds", 601), ("transport_wait_deadline_seconds", 661),
])
def test_each_mutable_intent_field_is_bound(field, value):
    original = make_intent()
    changed = replace(original, **{field: value})
    assert changed.intent_sha256 != original.intent_sha256
    with pytest.raises(IntentRejected, match="digest mismatch"):
        load(changed.canonical_bytes(), digest=original.intent_sha256)


def test_exact_new_protected_revision_changes_digest():
    original = make_intent()
    changed = make_intent(candidate_head_sha="b" * 40, protected_revision="b" * 40, source_revision="b" * 40)
    assert changed.intent_sha256 != original.intent_sha256


@pytest.mark.parametrize("field,value", [
    ("deployment_attempt_id", "12345678-1234-1234-9234-123456789abc"),
    ("confirmation_action_id", "abcdefabcdef4abc7abcdefabcdefabc"),
    ("owner_fingerprint", "plain-token"), ("owner_fingerprint", None),
    ("candidate_project", "../other"), ("candidate_head_sha", "b" * 40),
    ("source_revision", "b" * 40), ("protected_revision", "b" * 40),
    ("script_blob_sha", "b" * 39), ("script_sha256", "B" * 64),
    ("compose_config_sha256", "e" * 63), ("helper_image_id", "latest"),
    ("daemon_fingerprint", "opaque"), ("state_volume", "/tmp/state"),
    ("state_volume_fingerprint", ""), ("directory_identity", "001:2"),
    ("directory_identity", "1:0"), ("network_fingerprints_sha256", 123),
    ("audit_endpoint_fingerprint", "secret"), ("secret_fingerprint", "plaintext"),
    ("prior_lkg_sha256", "unknown"), ("prior_topology_fingerprint", "secret"),
    ("site_image_ref", "absent"), ("site_image_ref", "-bad"),
    ("site_image_ref", "registry.example/gpakoh/xloud-intake:" + "a" * 40),
    ("intake_image_ref", "registry.example/x\n"), ("site_image_id", fp("8")),
    ("intake_image_id", "sha256:short"), ("stability_seconds", True),
    ("stability_seconds", 89), ("stability_seconds", 301), ("stability_seconds", 90.0),
    ("execution_deadline_seconds", 179), ("execution_deadline_seconds", 871),
    ("transport_wait_deadline_seconds", 629), ("transport_wait_deadline_seconds", 901),
])
def test_invalid_intent_refused(field, value):
    with pytest.raises(IntentRejected):
        make_intent(**{field: value})


@pytest.mark.parametrize("mutator", [
    lambda raw: raw + b"\n",
    lambda raw: b" " + raw,
    lambda raw: raw.replace(b'"schema":', b'"schema":"xloud-linked-deploy-intent-v1","schema":', 1),
    lambda raw: raw.replace(b'"purpose":"deploy"', b'"purpose":"rollback"'),
    lambda raw: raw.replace(b'"repository":"gpakoh/xloud"', b'"repository":"gpakoh/other"'),
    lambda raw: raw.replace(b'"schema":"xloud-linked-deploy-intent-v1"', b'"schema":"v2"'),
    lambda raw: raw[:-1] + b',"confirm_token":"secret"}',
    lambda raw: raw.replace(b'"stability_seconds":90', b'"stability_seconds":90.0'),
    lambda raw: raw.replace(b'"stability_seconds":90', b'"stability_seconds":NaN'),
    lambda raw: raw.replace(b'"stability_seconds":90,', b''),
    lambda raw: b'[]', lambda raw: b'\xff', lambda raw: b'[' * 4000 + b']' * 4000,
    lambda raw: b'x' * 8193,
])
def test_noncanonical_or_invalid_journal_bytes(mutator):
    raw = mutator(make_intent().canonical_bytes())
    with pytest.raises(IntentRejected):
        load(raw)


def test_owner_fence_requires_independent_identity():
    with pytest.raises(IntentRejected, match="owner mismatch"):
        load(make_intent().canonical_bytes(), owner=fp("9"))


def test_deadline_boundaries():
    make_intent(stability_seconds=300, execution_deadline_seconds=390, transport_wait_deadline_seconds=420)
    make_intent(stability_seconds=90, execution_deadline_seconds=870, transport_wait_deadline_seconds=900)


@pytest.mark.parametrize("field,value", [
    ("deployment_attempt_id", "12345678-1234-4234-9234-123456789abd"),
    ("intent_sha256", "d" * 64), ("accepted_lkg_sha256", "5" * 64),
    ("accepted_lkg_sha256", "absent"), ("source_revision", "b" * 40),
    ("site_image_ref", "registry.example/other:latest"), ("intake_image_ref", "registry.example/other:latest"),
    ("site_image_id", fp("9")), ("intake_image_id", fp("9")),
    ("site_container_id", "c" * 64), ("intake_container_id", "short"),
    ("stability_seconds", 91), ("stability_seconds", 90.0),
    ("daemon_fingerprint", fp("9")), ("state_volume_fingerprint", fp("9")),
    ("directory_identity", "123:457"), ("pending_absent", False), ("pending_absent", 1),
    ("observed_committing_pending_sha256", "short"),
])
def test_readback_drift_refused(field, value):
    intent = make_intent()
    with pytest.raises(IntentRejected):
        acceptance_expectation(intent, make_observation(intent, **{field: value}))


@pytest.mark.parametrize("independent", [None, "d" * 64])
def test_intent_to_existing_acceptance_parser(independent):
    intent = make_intent()
    obs = make_observation(intent, observed_committing_pending_sha256=independent)
    expected = acceptance_expectation(intent, obs)
    frame = (
        "status=accepted\n"
        f"deployment_attempt_id={intent.deployment_attempt_id}\nintent_sha256={intent.intent_sha256}\n"
        f"accepted_lkg_sha256={obs.accepted_lkg_sha256}\ncommitting_pending_sha256={'d' * 64}\n"
        f"source_revision={intent.source_revision}\nsite_image_id={intent.site_image_id}\n"
        f"intake_image_id={intent.intake_image_id}\nsite_container_id={obs.site_container_id}\n"
        f"intake_container_id={obs.intake_container_id}\nstability_seconds=90\n"
    )
    proof = validate_deploy_acceptance(frame, expected=expected, exit_code=0, truncated=False, elapsed_seconds=91)
    assert proof.authorizes_mutation is False
    assert proof.committing_pending_independently_observed is (independent is not None)
    with pytest.raises(ProofRejected):
        validate_deploy_acceptance(frame.replace(intent.intent_sha256, "0" * 64), expected=expected,
                                   exit_code=0, truncated=False, elapsed_seconds=91)
