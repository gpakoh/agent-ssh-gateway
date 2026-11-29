"""Linked proof parser rejects untrusted and stale observations."""
from __future__ import annotations

import hashlib
import json
from dataclasses import replace

import pytest

from examples.mcp_server.xloud_linked_proof import (
    DeployAcceptanceExpectation,
    ProofExpectation,
    ProofMode,
    ProofRejected,
    ReleasePair,
    validate_deploy_acceptance,
    validate_linked_proof,
    validate_qualification_envelope,
)

ATTEMPT = "01234567-89ab-4cde-8123-456789abcdef"
INTENT = "a" * 64
LKG = "b" * 64
PENDING = "c" * 64
SITE = "d" * 64
INTAKE = "e" * 64
RELEASE = ReleasePair("1" * 40, "sha256:" + "2" * 64, "sha256:" + "3" * 64)
TARGET = ReleasePair("4" * 40, "sha256:" + "5" * 64, "sha256:" + "6" * 64)
START_SITE = "2026-11-27T08:01:02.123456789Z"
START_INTAKE = "2026-11-27T08:00:59.01Z"


def expectation(mode=ProofMode.STABILITY):
    return ProofExpectation(
        mode=mode,
        deployment_attempt_id=ATTEMPT,
        intent_sha256=INTENT,
        accepted_lkg_sha256=LKG,
        accepted=RELEASE,
        target=TARGET if mode is ProofMode.POSTACCEPTED else RELEASE,
        site_container_id=SITE,
        intake_container_id=INTAKE,
        pending_sha256=None if mode is ProofMode.POSTACCEPTED else PENDING,
        stability_seconds=90 if mode is ProofMode.STABILITY else None,
        site_started_at=START_SITE if mode is ProofMode.STABILITY else None,
        intake_started_at=START_INTAKE if mode is ProofMode.STABILITY else None,
    )


def sample(mode=ProofMode.STABILITY):
    # Independent transcription of the three linked stdout contracts. Do not
    # generate this fixture with the production parser's expected-field helper.
    if mode is ProofMode.STABILITY:
        head = (
            "status=commit_reconciliation_stability_ok\n"
            f"pending_sha256={PENDING}\nstability_seconds=90\n"
            f"site_started_at={START_SITE}\nintake_started_at={START_INTAKE}\n"
        )
    elif mode is ProofMode.PREFLIGHT:
        head = f"status=commit_reconciliation_preflight_ok\npending_sha256={PENDING}\n"
    else:
        head = "status=postaccepted_preflight_ok\n"
    target = TARGET if mode is ProofMode.POSTACCEPTED else RELEASE
    scope = (
        "local_stability_and_route_only" if mode is ProofMode.STABILITY
        else "local_state_and_image_identity_only"
    )
    return head + (
        f"deployment_attempt_id={ATTEMPT}\nintent_sha256={INTENT}\n"
        f"accepted_lkg_sha256={LKG}\naccepted_site_container_id={SITE}\n"
        f"accepted_intake_container_id={INTAKE}\naccepted_source_revision={RELEASE.revision}\n"
        f"accepted_site_image_id={RELEASE.site_image_id}\n"
        f"accepted_intake_image_id={RELEASE.intake_image_id}\n"
        f"target_source_revision={target.revision}\ntarget_site_image_id={target.site_image_id}\n"
        f"target_intake_image_id={target.intake_image_id}\nscope={scope}\n"
    )


def validate(stdout, expected=None, **kwargs):
    return validate_linked_proof(
        stdout, expected=expected if expected is not None else expectation(),
        **({"exit_code": 0, "truncated": False, "elapsed_seconds": 90.1} | kwargs),
    )


@pytest.mark.parametrize("mode,count", [
    (ProofMode.POSTACCEPTED, 13), (ProofMode.PREFLIGHT, 14), (ProofMode.STABILITY, 17),
])
def test_linked_formats(mode, count):
    stdout = sample(mode)
    assert len(stdout.splitlines()) == count
    result = validate(stdout, expectation(mode))
    assert result.mode is mode
    assert result.stdout_sha256 == hashlib.sha256(stdout.encode("ascii")).hexdigest()
    assert result.authorizes_mutation is False


@pytest.mark.parametrize("key", [
    "deployment_attempt_id", "intent_sha256", "pending_sha256", "accepted_lkg_sha256",
    "accepted_site_container_id", "accepted_intake_container_id", "accepted_source_revision",
    "accepted_site_image_id", "accepted_intake_image_id", "target_source_revision",
    "target_site_image_id", "target_intake_image_id", "scope", "status", "stability_seconds",
    "site_started_at", "intake_started_at",
])
def test_each_field_bound_to_independent_expected_value(key):
    stdout = "\n".join(
        f"{key}=unexpected-private-value" if line.startswith(key + "=") else line
        for line in sample().splitlines()
    ) + "\n"
    with pytest.raises(ProofRejected) as exc:
        validate(stdout)
    assert "unexpected-private-value" not in str(exc.value)


@pytest.mark.parametrize("transform", [
    lambda s: s.rstrip("\n"),
    lambda s: s.replace("\n", "\r\n"),
    lambda s: s + "\n",
    lambda s: s + "status=commit_reconciliation_stability_ok\n",
    lambda s: s + "extra=secret\n",
    lambda s: s + "x=" + "a" * 4096 + "\n",
    lambda s: s.replace("status=", "status=\x00"),
    lambda s: s.replace("status=", "status=\x7f"),
    lambda s: s.replace("status=", "status=é"),
    lambda s: "\n".join(line for line in s.splitlines() if not line.startswith("intent_sha256=")) + "\n",
    lambda s: "\n".join(line for line in s.splitlines() if not line.startswith(("intent_sha256=", "deployment_attempt_id="))) + "\n",
])
def test_malformed_and_legacy_frames_rejected(transform):
    with pytest.raises(ProofRejected):
        validate(transform(sample()))


@pytest.mark.parametrize("metadata", [
    {"exit_code": False}, {"exit_code": 1}, {"exit_code": 0.0},
    {"truncated": True}, {"truncated": 0}, {"truncated": None},
    {"elapsed_seconds": float("nan")}, {"elapsed_seconds": float("inf")},
    {"elapsed_seconds": -1}, {"elapsed_seconds": 89.999},
    {"elapsed_seconds": True}, {"elapsed_seconds": "90"},
    {"elapsed_seconds": 10**1000},
])
def test_unverified_transport_rejected(metadata):
    with pytest.raises(ProofRejected):
        validate(sample(), **metadata)


@pytest.mark.parametrize("changes", [
    {"deployment_attempt_id": ATTEMPT.replace("4cde", "1cde")},
    {"deployment_attempt_id": ATTEMPT.upper()},
    {"deployment_attempt_id": ATTEMPT.replace("8123", "0123")},
    {"intent_sha256": "a" * 63},
    {"site_container_id": INTAKE},
    {"pending_sha256": None},
    {"target": TARGET},
    {"accepted": ReleasePair(RELEASE.revision, RELEASE.site_image_id, RELEASE.site_image_id)},
    {"site_started_at": "0001-01-01T00:00:00Z"},
    {"site_started_at": "2026-02-30T00:00:00Z"},
    {"site_started_at": "2026-11-27T24:00:00Z"},
    {"site_started_at": "2026-11-27T00:00:00+00:00"},
    {"site_started_at": "2026-11-27T00:00:00.1234567890Z"},
    {"stability_seconds": 89}, {"stability_seconds": 301}, {"stability_seconds": True},
    {"mode": "commit-reconcile-stability"},
])
def test_invalid_independent_expectation_is_rejected(changes):
    expected = replace(expectation(), **changes)
    with pytest.raises(ProofRejected):
        validate(sample(), expected)


@pytest.mark.parametrize("mode,changes", [
    (ProofMode.POSTACCEPTED, {"pending_sha256": PENDING}),
    (ProofMode.POSTACCEPTED, {"stability_seconds": 90}),
    (ProofMode.PREFLIGHT, {"site_started_at": START_SITE}),
])
def test_cross_mode_expectation_rejected(mode, changes):
    with pytest.raises(ProofRejected):
        validate(sample(mode), replace(expectation(mode), **changes))


def test_stability_upper_boundary_and_exact_nanoseconds():
    expected = replace(expectation(), stability_seconds=300)
    stdout = sample().replace("stability_seconds=90\n", "stability_seconds=300\n")
    assert validate(stdout, expected, elapsed_seconds=300).authorizes_mutation is False
    with pytest.raises(ProofRejected):
        validate(stdout.replace("123456789Z", "123456788Z"), expected, elapsed_seconds=300)



def deploy_expectation():
    return DeployAcceptanceExpectation(
        deployment_attempt_id=ATTEMPT,
        intent_sha256=INTENT,
        accepted_lkg_sha256=LKG,
        release=RELEASE,
        site_container_id=SITE,
        intake_container_id=INTAKE,
        stability_seconds=90,
        pending_absent=True,
    )


def deploy_sample():
    # Independent transcription of deploy-xloud.sh lines 1116–1128.
    return (
        "status=accepted\n"
        f"deployment_attempt_id={ATTEMPT}\nintent_sha256={INTENT}\n"
        f"accepted_lkg_sha256={LKG}\ncommitting_pending_sha256={PENDING}\n"
        f"source_revision={RELEASE.revision}\nsite_image_id={RELEASE.site_image_id}\n"
        f"intake_image_id={RELEASE.intake_image_id}\nsite_container_id={SITE}\n"
        f"intake_container_id={INTAKE}\nstability_seconds=90\n"
    )


def validate_deploy(stdout=None, expected=None, **metadata):
    return validate_deploy_acceptance(
        deploy_sample() if stdout is None else stdout,
        expected=deploy_expectation() if expected is None else expected,
        **({"exit_code": 0, "truncated": False, "elapsed_seconds": 90.1} | metadata),
    )


@pytest.mark.parametrize("independent", [None, PENDING])
def test_deploy_accepted_pending_digest_is_not_implicitly_verified(independent):
    stdout = deploy_sample()
    assert len(stdout.splitlines()) == 11
    result = validate_deploy(stdout, replace(
        deploy_expectation(), observed_committing_pending_sha256=independent,
    ))
    assert result.stdout_sha256 == hashlib.sha256(stdout.encode("ascii")).hexdigest()
    assert result.reported_committing_pending_sha256 == PENDING
    assert result.committing_pending_independently_observed is (independent is not None)
    assert result.authorizes_mutation is False


@pytest.mark.parametrize("key", [
    "status", "deployment_attempt_id", "intent_sha256", "accepted_lkg_sha256",
    "committing_pending_sha256", "source_revision", "site_image_id", "intake_image_id",
    "site_container_id", "intake_container_id", "stability_seconds",
])
def test_deploy_all_fields_validated(key):
    stdout = "\n".join(
        f"{key}=unexpected-private-value" if line.startswith(key + "=") else line
        for line in deploy_sample().splitlines()
    ) + "\n"
    with pytest.raises(ProofRejected) as exc:
        validate_deploy(stdout)
    assert "unexpected-private-value" not in str(exc.value)


@pytest.mark.parametrize("absence", [False, None, 0, 1, "true"])
def test_deploy_requires_independent_pending_absence(absence):
    with pytest.raises(ProofRejected):
        validate_deploy(expected=replace(deploy_expectation(), pending_absent=absence))


@pytest.mark.parametrize("digest", ["f" * 64, "C" * 64, "", False])
def test_deploy_known_committing_digest_must_match(digest):
    with pytest.raises(ProofRejected):
        validate_deploy(expected=replace(
            deploy_expectation(), observed_committing_pending_sha256=digest,
        ))


@pytest.mark.parametrize("changes", [
    {"release": TARGET}, {"site_container_id": INTAKE},
    {"accepted_lkg_sha256": "f" * 64}, {"stability_seconds": 89},
    {"stability_seconds": 301}, {"stability_seconds": True},
    {"deployment_attempt_id": ATTEMPT.upper()},
])
def test_deploy_stale_or_invalid_independent_identity(changes):
    with pytest.raises(ProofRejected):
        validate_deploy(expected=replace(deploy_expectation(), **changes))


@pytest.mark.parametrize("metadata", [
    {"exit_code": False}, {"exit_code": 124}, {"truncated": True},
    {"truncated": None}, {"elapsed_seconds": 89.999},
    {"elapsed_seconds": float("nan")}, {"elapsed_seconds": 3601},
])
def test_deploy_transport_uncertainty(metadata):
    with pytest.raises(ProofRejected):
        validate_deploy(**metadata)


@pytest.mark.parametrize("transform", [
    lambda s: s.rstrip("\n"), lambda s: s.replace("\n", "\r\n"),
    lambda s: s + "status=accepted\n", lambda s: s + "unknown=secret\n",
    lambda s: s.replace("status=", "status=\x00"),
    lambda s: s.replace("status=", "status=é"),
    lambda s: "\n".join(line for line in s.splitlines()
                           if not line.startswith("committing_pending_sha256=")) + "\n",
    lambda s: "\n".join(line for line in s.splitlines() if not line.startswith((
        "deployment_attempt_id=", "intent_sha256=", "accepted_lkg_sha256=",
        "committing_pending_sha256=",
    ))) + "\n",
    lambda s: sample(),
])
def test_deploy_rejects_legacy_truncated_or_cross_mode_output(transform):
    with pytest.raises(ProofRejected):
        validate_deploy(transform(deploy_sample()))


SCRIPT_DIGEST = '9' * 64
DIRECTORY_IDENTITY = '2049:12345'


def qualification_payload(mode=ProofMode.STABILITY):
    stdout = sample(mode)
    return {
        'version': 2, 'mode': mode.value, 'scope': 'bounded_linked_qualification_only',
        'authorizes_mutation': False, 'exit_code': 0, 'truncated': False,
        'elapsed_seconds': 90.0 if mode is ProofMode.STABILITY else 0.5,
        'stdout': stdout, 'stdout_sha256': hashlib.sha256(stdout.encode('ascii')).hexdigest(),
        'directory_identity': DIRECTORY_IDENTITY, 'script_sha256': SCRIPT_DIGEST,
    }


def qualification_frame(payload):
    return json.dumps(payload, sort_keys=True) + '\n'


def validate_qualification(raw=None, *, mode=ProofMode.STABILITY, **overrides):
    return validate_qualification_envelope(
        qualification_frame(qualification_payload(mode)) if raw is None else raw,
        **({
            'expected': expectation(mode), 'expected_script_sha256': SCRIPT_DIGEST,
            'expected_directory_identity': DIRECTORY_IDENTITY, 'exit_code': 0,
            'truncated': False, 'elapsed_seconds': 91.0,
        } | overrides),
    )


@pytest.mark.parametrize('mode', list(ProofMode))
def test_qualification_envelope_matches_exact_helper_output(mode):
    result = validate_qualification(mode=mode)
    assert result.mode is mode
    assert result.stdout_sha256 == qualification_payload(mode)['stdout_sha256']
    assert result.authorizes_mutation is False


@pytest.mark.parametrize('key,value', [
    ('version', 1), ('version', 2.0), ('mode', 'deploy'), ('scope', 'unknown'),
    ('authorizes_mutation', True), ('authorizes_mutation', 0), ('exit_code', False),
    ('exit_code', 124), ('truncated', True), ('truncated', 0),
    ('elapsed_seconds', 89.999), ('elapsed_seconds', 91.001),
    ('elapsed_seconds', float('nan')), ('elapsed_seconds', float('inf')),
    ('elapsed_seconds', True), ('stdout_sha256', 'f' * 64),
    ('directory_identity', '2049:54321'), ('script_sha256', 'f' * 64),
    ('stdout', 'unexpected-private-value'),
])
def test_qualification_rejects_each_untrusted_envelope_field(key, value):
    payload = qualification_payload() | {key: value}
    with pytest.raises(ProofRejected) as exc:
        validate_qualification(qualification_frame(payload))
    assert 'unexpected-private-value' not in str(exc.value)


@pytest.mark.parametrize('key', list(qualification_payload()))
def test_qualification_rejects_missing_field(key):
    payload = qualification_payload()
    del payload[key]
    with pytest.raises(ProofRejected):
        validate_qualification(qualification_frame(payload))


@pytest.mark.parametrize('mutate', [
    lambda s: s[:-1], lambda s: s + '\n[output truncated]', lambda s: s + '{}\n',
    lambda s: s.replace('"version": 2', '"version": 1, "version": 2'),
    lambda s: s.replace('"version": 2', '"extra": "unexpected-private-value", "version": 2'),
    lambda s: ' ' * 16385 + s, lambda s: '[' * 1000 + '0' + ']' * 1000 + '\n',
])
def test_qualification_rejects_incomplete_or_ambiguous_outer_frame(mutate):
    with pytest.raises(ProofRejected) as exc:
        validate_qualification(mutate(qualification_frame(qualification_payload())))
    assert 'unexpected-private-value' not in str(exc.value)


@pytest.mark.parametrize('overrides', [
    {'exit_code': 1}, {'exit_code': False}, {'truncated': True}, {'truncated': None},
    {'elapsed_seconds': 89.999}, {'elapsed_seconds': float('nan')},
    {'expected_script_sha256': 'f' * 64}, {'expected_script_sha256': None},
    {'expected_directory_identity': '2049:12346'}, {'expected_directory_identity': None},
])
def test_qualification_rejects_outer_transport_or_independent_lease(overrides):
    with pytest.raises(ProofRejected):
        validate_qualification(**overrides)


def test_qualification_valid_hash_does_not_replace_independent_proof_validation():
    payload = qualification_payload()
    payload['stdout'] = payload['stdout'].replace(ATTEMPT, '11234567-89ab-4cde-8123-456789abcdef')
    payload['stdout_sha256'] = hashlib.sha256(payload['stdout'].encode('ascii')).hexdigest()
    with pytest.raises(ProofRejected):
        validate_qualification(qualification_frame(payload))
