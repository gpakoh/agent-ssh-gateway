"""Fixed runner argument contract; never dispatch a Docker command."""
from __future__ import annotations

from dataclasses import replace

import pytest

from examples.mcp_server.mcp_infra.xloud_qualification_command import (
    build_same_release_qualification_args,
)
from examples.mcp_server.xloud_linked_proof import (
    ProofExpectation,
    ProofMode,
    ProofRejected,
    ReleasePair,
)
from scripts import xloud_deploy_contract_runner as runner
from tests.test_xloud_deploy_intent import make_intent
from tests.test_xloud_linked_proof import START_INTAKE, START_SITE

SOURCE = "/workspace/candidate xloud"
OPERATOR = "/workspace/site-audit-platform"


def expectation(intent, mode=ProofMode.STABILITY):
    pair = ReleasePair(intent.source_revision, intent.site_image_id, intent.intake_image_id)
    return ProofExpectation(
        mode=mode,
        deployment_attempt_id=intent.deployment_attempt_id,
        intent_sha256=intent.intent_sha256,
        accepted_lkg_sha256="9" * 64,
        accepted=pair,
        target=pair,
        site_container_id="b" * 64,
        intake_container_id="c" * 64,
        pending_sha256=None if mode is ProofMode.POSTACCEPTED else "8" * 64,
        stability_seconds=intent.stability_seconds if mode is ProofMode.STABILITY else None,
        site_started_at=START_SITE if mode is ProofMode.STABILITY else None,
        intake_started_at=START_INTAKE if mode is ProofMode.STABILITY else None,
    )


def build(intent, expected, **paths):
    return build_same_release_qualification_args(
        intent=intent, expected=expected,
        **({"candidate_root": SOURCE, "operator_root": OPERATOR} | paths),
    )


@pytest.mark.parametrize("mode", list(ProofMode))
def test_exact_runner_arguments_are_bound_to_same_release(mode):
    intent = make_intent()
    expected = expectation(intent, mode)
    args = build(intent, expected)
    assert isinstance(args, tuple)
    flags = dict(zip(args[::2], args[1::2], strict=True))
    assert len(flags) * 2 == len(args)
    wanted = {
        "--mode": mode.value,
        "--script": SOURCE + "/deploy-xloud.sh",
        "--source-root": SOURCE,
        "--operator-root": OPERATOR,
        "--env-file": OPERATOR + "/.env",
        "--state-dir": "/var/lib/xloud-deploy-state",
        "--site-image": intent.site_image_ref,
        "--intake-image": intent.intake_image_ref,
        "--site-image-id": intent.site_image_id,
        "--intake-image-id": intent.intake_image_id,
        "--source-revision": intent.source_revision,
        "--secret-fingerprint": intent.secret_fingerprint,
        "--stability-seconds": "90",
        "--timeout": "600",
        "--expected-script-sha256": intent.script_sha256,
        "--expected-deployment-attempt-id": intent.deployment_attempt_id,
        "--expected-intent-sha256": intent.intent_sha256,
        "--expected-lkg-sha256": expected.accepted_lkg_sha256,
        "--expected-accepted-site-ref": intent.site_image_ref,
        "--expected-accepted-intake-ref": intent.intake_image_ref,
        "--expected-accepted-stability-seconds": str(intent.stability_seconds),
        "--expected-pending-sha256": expected.pending_sha256 or "absent",
        "--expected-directory-identity": intent.directory_identity,
    }
    if mode is not ProofMode.POSTACCEPTED:
        wanted["--expected-prior-lkg-sha256"] = intent.prior_lkg_sha256
    if mode is ProofMode.STABILITY:
        wanted.update({"--expected-site-started-at": START_SITE, "--expected-intake-started-at": START_INTAKE})
    assert flags == wanted


@pytest.mark.parametrize("changes", [
    {"mode": "deploy"},
    {"mode": "recover"},
    {"deployment_attempt_id": "12345678-1234-4234-9234-123456789abd"},
    {"intent_sha256": "0" * 64},
    {"accepted_lkg_sha256": "5" * 64},
    {"pending_sha256": "9" * 64},
    {"site_container_id": "c" * 64},
    {"pending_sha256": None},
    {"site_started_at": "invalid"},
    {"stability_seconds": 91},
    {"stability_seconds": True},
])
def test_inconsistent_expectation_is_rejected(changes):
    intent = make_intent()
    with pytest.raises(ProofRejected):
        build(intent, replace(expectation(intent), **changes))


@pytest.mark.parametrize("mode", list(ProofMode))
def test_different_future_target_requires_separate_contract(mode):
    intent = make_intent()
    expected = expectation(intent, mode)
    different = ReleasePair("f" * 40, "sha256:" + "1" * 64, "sha256:" + "2" * 64)
    with pytest.raises(ProofRejected):
        build(intent, replace(expected, target=different))
    with pytest.raises(ProofRejected):
        build(intent, replace(expected, accepted=different, target=different))


@pytest.mark.parametrize("path", ["/", "relative", "/x/../y", "/x/./y", "/x//y", "/x/", "/x,y", "/x\ny", "//x", "/x\x00y"])
def test_noncanonical_paths_refused(path):
    intent = make_intent()
    with pytest.raises(ProofRejected):
        build(intent, expectation(intent), candidate_root=path)


@pytest.mark.parametrize("paths", [
    {"operator_root": SOURCE},
    {"operator_root": SOURCE + "/nested"},
    {"candidate_root": OPERATOR + "/nested"},
])
def test_overlapping_roots_refused(paths):
    intent = make_intent()
    with pytest.raises(ProofRejected):
        build(intent, expectation(intent), **paths)


@pytest.mark.parametrize("mode", list(ProofMode))
def test_runner_parser_accepts_exact_bound_arguments(mode):
    intent = make_intent(stability_seconds=120, execution_deadline_seconds=500)
    expected = expectation(intent, mode)
    parsed = runner._parser().parse_args(build(intent, expected))
    assert parsed.mode == mode.value
    assert parsed.expected_deployment_attempt_id == intent.deployment_attempt_id
    assert parsed.expected_intent_sha256 == intent.intent_sha256
    assert parsed.expected_script_sha256 == intent.script_sha256
    assert parsed.expected_directory_identity == intent.directory_identity
    assert parsed.timeout == 500 and parsed.stability_seconds == 120
    assert parsed.expected_pending_sha256 == (expected.pending_sha256 or "absent")
    assert parsed.expected_prior_lkg_sha256 == (None if mode is ProofMode.POSTACCEPTED else intent.prior_lkg_sha256)
    assert parsed.expected_accepted_site_ref == intent.site_image_ref
    assert parsed.expected_accepted_intake_ref == intent.intake_image_ref
    assert parsed.expected_accepted_stability_seconds == intent.stability_seconds
    assert parsed.expected_site_started_at == expected.site_started_at
    assert parsed.expected_intake_started_at == expected.intake_started_at
