from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path

import pytest

from scripts import xloud_deploy_contract_runner as runner

SECRET = "synthetic-operator-credential"
LINKED_ENV = (
    "XLOUD_DEPLOYMENT_ATTEMPT_ID",
    "XLOUD_INTENT_SHA256",
    "XLOUD_EXPECTED_PRIOR_LKG_SHA256",
    "XLOUD_EXPECTED_ACCEPTED_LKG_SHA256",
    "XLOUD_EXPECTED_PENDING_SHA256",
)


@pytest.fixture
def args(tmp_path, monkeypatch):
    for key in LINKED_ENV:
        monkeypatch.delenv(key, raising=False)
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    script = tmp_path / "deploy.sh"
    script.write_text("printf 'status=preflight_ok\\n'\n")
    env = tmp_path / "operator.env"
    env.write_text(f"AUDIT_CONTROL_API_KEY={SECRET}\n")
    return argparse.Namespace(
        mode="preflight", source_root=str(tmp_path), operator_root=str(tmp_path),
        script=str(script), env_file=str(env), state_dir=str(state), source_revision="a" * 40,
        site_image="registry.example/site:release", intake_image="registry.example/intake:release",
        site_image_id="sha256:" + "1" * 64, intake_image_id="sha256:" + "2" * 64,
        secret_fingerprint=runner._fingerprint(SECRET), stability_seconds=90, timeout=60,
    )


@pytest.mark.parametrize("mode", ["preflight", "deploy", "recover"])
@pytest.mark.parametrize("key", LINKED_ENV)
def test_unbound_linked_environment_refused_before_child(args, monkeypatch, key, mode):
    args.mode = mode
    monkeypatch.setenv(key, "")  # Presence, including empty, is meaningful to shell contract.
    with pytest.raises(ValueError, match="unbound linked"):
        runner._run(args)


def test_normal_legacy_helper_unchanged(args):
    result = runner._run(args)
    assert result["version"] == 1
    assert result["exit_code"] == 0
    assert result["stdout_tail"] == ["status=preflight_ok"]


def test_legacy_inspect_no_dispatch_even_with_ambient_value(args, monkeypatch):
    args.mode = "inspect"
    monkeypatch.setenv(LINKED_ENV[0], "unbound")
    result = runner._run(args)
    assert result["mode"] == "inspect"
    assert result["exit_code"] == 0


ATTEMPT = "12345678-1234-4234-8234-123456789abc"
INTENT = "b" * 64
STAMP_SITE = "2026-10-14T12:00:00.123456789Z"
STAMP_INTAKE = "2026-10-14T12:00:01Z"


def write_state(path, data):
    raw = "".join(f"{k}={v}\n" for k, v in data.items()).encode("ascii")
    path.write_bytes(raw)
    path.chmod(0o600)
    return hashlib.sha256(raw).hexdigest()


# Independent fixture of the source-owned linked state and stdout contract.
def prepare_proof(args, mode):
    args.mode = mode
    args.expected_site_started_at = None
    args.expected_intake_started_at = None
    args.expected_deployment_attempt_id = ATTEMPT
    args.expected_intent_sha256 = INTENT
    path = Path(args.state_dir)
    info = path.stat()
    args.expected_directory_identity = f"{info.st_dev}:{info.st_ino}"
    common = {
        "SOURCE_REVISION": args.source_revision,
        "SITE_IMAGE": args.site_image, "INTAKE_IMAGE": args.intake_image,
        "SITE_IMAGE_ID": args.site_image_id, "INTAKE_IMAGE_ID": args.intake_image_id,
        "DEPLOYMENT_ATTEMPT_ID": ATTEMPT, "INTENT_SHA256": INTENT,
    }
    lkg = dict(common, STATE_VERSION="2", SITE_CONTAINER_ID="3" * 64,
               INTAKE_CONTAINER_ID="4" * 64, SITE_IPV4="192.0.2.149", STABILITY_SECONDS="90")
    args.expected_lkg_sha256 = write_state(path / "lkg.state", lkg)
    args.expected_pending_sha256 = "absent"
    args.expected_prior_lkg_sha256 = None if mode == "postaccepted-preflight" else "absent"
    args.expected_accepted_site_ref = args.site_image
    args.expected_accepted_intake_ref = args.intake_image
    args.expected_accepted_stability_seconds = 90
    fields = {
        "status": "postaccepted_preflight_ok",
        "deployment_attempt_id": ATTEMPT, "intent_sha256": INTENT,
        "accepted_lkg_sha256": args.expected_lkg_sha256,
        "accepted_site_container_id": "3" * 64, "accepted_intake_container_id": "4" * 64,
        "accepted_source_revision": args.source_revision,
        "accepted_site_image_id": args.site_image_id, "accepted_intake_image_id": args.intake_image_id,
        "target_source_revision": args.source_revision,
        "target_site_image_id": args.site_image_id, "target_intake_image_id": args.intake_image_id,
        "scope": "local_state_and_image_identity_only",
    }
    if mode != "postaccepted-preflight":
        pending = dict(common, STATE_VERSION="3", PHASE="committing", PREVIOUS_LKG_SHA256="absent")
        for role in ("SITE", "INTAKE"):
            for suffix in ("CID", "REF", "IMAGE_ID"):
                pending[f"PREVIOUS_{role}_{suffix}"] = "absent"
        args.expected_pending_sha256 = write_state(path / "pending.state", pending)
        fields.update(status="commit_reconciliation_preflight_ok", pending_sha256=args.expected_pending_sha256)
    if mode == "commit-reconcile-stability":
        args.expected_site_started_at = STAMP_SITE
        args.expected_intake_started_at = STAMP_INTAKE
        fields.update(status="commit_reconciliation_stability_ok", scope="local_stability_and_route_only",
                      stability_seconds="90", site_started_at=STAMP_SITE, intake_started_at=STAMP_INTAKE)
    return fields


def set_script(args, source):
    path = Path(args.script)
    path.write_text(source, encoding="utf-8")
    args.expected_script_sha256 = hashlib.sha256(path.read_bytes()).hexdigest()


def frame(fields):
    return "".join(f"{k}={v}\n" for k, v in fields.items())


def shell_frame(fields):
    return "cat <<'EOF'\n" + frame(fields) + "EOF\n"


@pytest.mark.parametrize("mode", ["postaccepted-preflight", "commit-reconcile-preflight"])
def test_real_qualification_transport_matches_gateway_parser(args, mode):
    from examples.mcp_server.xloud_linked_proof import (
        ProofExpectation,
        ProofMode,
        ReleasePair,
        validate_linked_proof,
    )

    fields = prepare_proof(args, mode)
    # Actual child sees the exact independently leased state, not inherited admission.
    source = f'test "$1" = {mode!r} || exit 3\n'
    source += f'test "$XLOUD_EXPECTED_ACCEPTED_LKG_SHA256" = {args.expected_lkg_sha256!r} || exit 4\n'
    if mode == "commit-reconcile-preflight":
        source += f'test "$XLOUD_EXPECTED_PENDING_SHA256" = {args.expected_pending_sha256!r} || exit 5\n'
    else:
        source += 'test -z "${XLOUD_EXPECTED_PENDING_SHA256+x}" || exit 6\n'
    set_script(args, source + shell_frame(fields))
    result = runner._run(args)
    assert result["version"] == 2 and result["authorizes_mutation"] is False
    assert result["stdout"] == frame(fields)
    assert result["truncated"] is False
    assert result["stdout_sha256"] == hashlib.sha256(frame(fields).encode()).hexdigest()
    pair = ReleasePair(args.source_revision, args.site_image_id, args.intake_image_id)
    expected = ProofExpectation(ProofMode(mode), ATTEMPT, INTENT, args.expected_lkg_sha256,
                                pair, pair, "3" * 64, "4" * 64,
                                pending_sha256=None if mode == "postaccepted-preflight" else args.expected_pending_sha256)
    proof = validate_linked_proof(result["stdout"], expected=expected, exit_code=result["exit_code"],
                           truncated=result["truncated"], elapsed_seconds=result["elapsed_seconds"])
    assert proof.stdout_sha256 == result["stdout_sha256"]
    assert proof.authorizes_mutation is False


@pytest.mark.parametrize("field,value", [
    ("expected_script_sha256", "0" * 64), ("expected_lkg_sha256", "0" * 64),
    ("expected_directory_identity", "0:0"), ("expected_pending_sha256", "0" * 64),
    ("expected_deployment_attempt_id", "12345678-1234-4234-8234-123456789abd"),
    ("expected_intent_sha256", "0" * 64), ("expected_script_sha256", None),
    ("expected_lkg_sha256", None), ("expected_pending_sha256", None),
    ("expected_directory_identity", None), ("stability_seconds", True),
    ("stability_seconds", 301),
])
def test_stale_or_missing_lease_never_starts_child(args, monkeypatch, field, value):
    fields = prepare_proof(args, "commit-reconcile-preflight")
    set_script(args, shell_frame(fields))
    setattr(args, field, value)
    def no_child(*a, **kw):
        pytest.fail("invalid leases reached child")
    monkeypatch.setattr(runner.subprocess, "Popen", no_child)
    with pytest.raises(ValueError):
        runner._run(args)


@pytest.mark.parametrize("mutation", ["duplicate", "unknown", "missing", "crlf", "no_lf", "wrong_value",
                                      "nonascii", "secret_stdout", "secret_stderr", "nonzero", "overflow_stdout", "overflow_stderr"])
def test_malformed_or_incomplete_child_never_publishes_proof(args, mutation):
    fields = prepare_proof(args, "postaccepted-preflight")
    if mutation == "duplicate":
        source = shell_frame(fields) + "echo status=postaccepted_preflight_ok\n"
    elif mutation == "unknown":
        source = shell_frame(dict(fields, unexpected="value"))
    elif mutation == "missing":
        del fields["scope"]
        source = shell_frame(fields)
    elif mutation == "crlf":
        source = "printf '%s\\r\\n' " + " ".join(repr(line) for line in frame(fields).splitlines()) + "\n"
    elif mutation == "no_lf":
        source = "printf %s " + repr(frame(fields).rstrip("\n")).replace("\\n", "\n") + "\n"
    elif mutation == "wrong_value":
        source = shell_frame(dict(fields, intent_sha256="0" * 64))
    elif mutation == "nonascii":
        source = shell_frame(fields) + "printf '\\377'\n"
    elif mutation == "secret_stdout":
        source = shell_frame(fields) + 'printf "%s\\n" "$XLOUD_AUDIT_CONTROL_API_KEY"\n'
    elif mutation == "secret_stderr":
        source = shell_frame(fields) + 'printf "%s\\n" "$XLOUD_AUDIT_CONTROL_API_KEY" >&2\n'
    elif mutation == "nonzero":
        source = shell_frame(fields) + "exit 3\n"
    elif mutation == "overflow_stdout":
        source = shell_frame(fields) + "head -c 4097 /dev/zero\n"
    else:
        source = shell_frame(fields) + "head -c 16385 /dev/zero >&2\n"
    set_script(args, source)
    with pytest.raises(ValueError) as exc:
        runner._run(args)
    assert SECRET not in str(exc.value)


@pytest.mark.parametrize("source", ["sleep 10\n", "exec 1>&- 2>&-; sleep 10\n", "sleep 10 & exit 0\n"])
def test_real_capture_deadline_including_pipe_holding_descendant(tmp_path, source):
    path = tmp_path / "read-only.sh"
    path.write_text(source)
    started = runner.time.monotonic()
    with pytest.raises(ValueError, match="deadline"):
        runner._capture_qualification(path, "postaccepted-preflight", cwd=tmp_path, env=dict(os.environ), timeout=0.15)
    assert runner.time.monotonic() - started < 3


@pytest.mark.parametrize("which", ["stdout", "stderr"])
def test_exact_stream_bound_not_truncated(tmp_path, which):
    path = tmp_path / "read-only.sh"
    path.write_text("head -c 4096 /dev/zero\n" if which == "stdout" else "head -c 16384 /dev/zero >&2\n")
    stdout, stderr, elapsed = runner._capture_qualification(path, "postaccepted-preflight", cwd=tmp_path,
                                                          env=dict(os.environ), timeout=5)
    assert len(stdout) == (4096 if which == "stdout" else 0)
    assert len(stderr) == (16384 if which == "stderr" else 0)
    assert 0 <= elapsed < 5


@pytest.mark.parametrize("mode", ["deploy", "recover", "preflight"])
def test_capture_never_runs_mutating_or_legacy_mode(tmp_path, mode):
    path = tmp_path / "read-only.sh"
    path.write_text("exit 0\n")
    with pytest.raises(ValueError, match="qualification mode"):
        runner._capture_qualification(path, mode, cwd=tmp_path, env=dict(os.environ), timeout=1)


@pytest.mark.parametrize("mutation", ["pending", "lkg", "script"])
def test_qualification_drift_after_actual_child_rejected(args, mutation):
    fields = prepare_proof(args, "postaccepted-preflight")
    if mutation == "pending":
        change = 'touch "$XLOUD_DEPLOY_STATE_DIR/pending.state"; chmod 600 "$XLOUD_DEPLOY_STATE_DIR/pending.state"\n'
    elif mutation == "lkg":
        change = 'printf "\\n" >> "$XLOUD_DEPLOY_STATE_DIR/lkg.state"\n'
    else:
        change = f"echo '# changed' >> {args.script!r}\n"
    set_script(args, shell_frame(fields) + change)
    with pytest.raises(ValueError):
        runner._run(args)


def test_stability_real_fast_child_cannot_claim_90_seconds(args):
    fields = prepare_proof(args, "commit-reconcile-stability")
    set_script(args, shell_frame(fields))
    with pytest.raises(ValueError, match="duration insufficient"):
        runner._run(args)


def test_stability_format_and_parser_with_simulated_clock(args, monkeypatch):
    from examples.mcp_server.xloud_linked_proof import (
        ProofExpectation,
        ProofMode,
        ReleasePair,
        validate_linked_proof,
    )
    fields = prepare_proof(args, "commit-reconcile-stability")
    set_script(args, shell_frame(fields))
    capture = runner._capture_qualification
    def simulated_elapsed(*a, **kw):
        stdout, stderr, _ = capture(*a, **kw)
        return stdout, stderr, 90.5
    monkeypatch.setattr(runner, "_capture_qualification", simulated_elapsed)
    result = runner._run(args)
    pair = ReleasePair(args.source_revision, args.site_image_id, args.intake_image_id)
    proof = validate_linked_proof(result["stdout"], expected=ProofExpectation(
        ProofMode.STABILITY, ATTEMPT, INTENT, args.expected_lkg_sha256, pair, pair, "3" * 64, "4" * 64,
        pending_sha256=args.expected_pending_sha256, stability_seconds=90,
        site_started_at=STAMP_SITE, intake_started_at=STAMP_INTAKE), exit_code=0,
        truncated=False, elapsed_seconds=result["elapsed_seconds"])
    assert proof.stdout_sha256 == result["stdout_sha256"]


@pytest.mark.parametrize("mode", ["postaccepted-preflight", "commit-reconcile-preflight", "commit-reconcile-stability"])
def test_unknown_ambient_admission_refused_even_for_qualification(args, monkeypatch, mode):
    fields = prepare_proof(args, mode)
    set_script(args, shell_frame(fields))
    monkeypatch.setenv("XLOUD_DEPLOYMENT_ATTEMPT_ID", ATTEMPT)
    with pytest.raises(ValueError, match="unbound linked"):
        runner._run(args)


def cli_args(args):
    values = []
    for key, value in vars(args).items():
        if value is not None:
            values.extend(("--" + key.replace("_", "-"), str(value)))
    return values


def test_cli_complete_qualification_envelope(args):
    import json
    import subprocess
    import sys

    fields = prepare_proof(args, "postaccepted-preflight")
    set_script(args, shell_frame(fields))
    proc = subprocess.run([sys.executable, str(Path(runner.__file__)), *cli_args(args)],
                          capture_output=True, text=True, timeout=5, check=True)
    payload = json.loads(proc.stdout)
    assert payload["stdout"] == frame(fields)
    assert payload["authorizes_mutation"] is False
    assert SECRET not in proc.stdout + proc.stderr


def test_cli_rejects_ambient_admission_without_child(args, monkeypatch):
    import json
    import subprocess
    import sys

    marker = Path(args.state_dir) / "child-ran"
    Path(args.script).write_text(f"touch {str(marker)!r}\n")
    args.mode = "deploy"
    monkeypatch.setenv(LINKED_ENV[0], ATTEMPT)
    proc = subprocess.run([sys.executable, str(Path(runner.__file__)), *cli_args(args)],
                          capture_output=True, text=True, timeout=5)
    assert proc.returncode == 2
    assert json.loads(proc.stdout) == {"version": 1, "error": "unbound linked deployment environment"}
    assert not marker.exists()


# Verbatim source-owned shell formatter, XLOUD blob b8633358 lines 547-578.
# Its length/FNV are checked against the protected source snapshot.
EMIT_ACCEPTED_PROOF = '''emit_accepted_proof() {
  if [ "$MODE" = "commit-reconcile-stability" ]; then
    echo "status=commit_reconciliation_stability_ok"
    echo "pending_sha256=$reconciliation_pending_sha"
    echo "stability_seconds=$STABILITY_SECONDS"
    echo "site_started_at=$initial_site_start"
    echo "intake_started_at=$initial_intake_start"
  elif [ "$MODE" = "commit-reconcile-preflight" ]; then
    echo "status=commit_reconciliation_preflight_ok"
    echo "pending_sha256=$reconciliation_pending_sha"
  else
    echo "status=postaccepted_preflight_ok"
  fi
  if [ -n "$accepted_attempt" ]; then
    echo "deployment_attempt_id=$accepted_attempt"
    echo "intent_sha256=$accepted_intent"
  fi
  echo "accepted_lkg_sha256=$accepted_state_hash"
  echo "accepted_site_container_id=$accepted_site_cid"
  echo "accepted_intake_container_id=$accepted_intake_cid"
  echo "accepted_source_revision=$accepted_revision"
  echo "accepted_site_image_id=$accepted_site_id"
  echo "accepted_intake_image_id=$accepted_intake_id"
  echo "target_source_revision=$SOURCE_REVISION"
  echo "target_site_image_id=$EXPECTED_SITE_IMAGE_ID"
  echo "target_intake_image_id=$EXPECTED_INTAKE_IMAGE_ID"
  if [ "$MODE" = "commit-reconcile-stability" ]; then
    echo "scope=local_stability_and_route_only"
  else
    echo "scope=local_state_and_image_identity_only"
  fi
}
'''


@pytest.mark.parametrize("mode", ["postaccepted-preflight", "commit-reconcile-preflight", "commit-reconcile-stability"])
def test_source_owned_emitter_qualification(args, monkeypatch, mode):
    import shlex

    digest = 2166136261
    for ch in EMIT_ACCEPTED_PROOF:
        digest = ((digest ^ ord(ch)) * 16777619) & 0xffffffff
    assert len(EMIT_ACCEPTED_PROOF) == 1337 and digest == 0x1497924b
    fields = prepare_proof(args, mode)
    assignments = {
        "accepted_attempt": ATTEMPT, "accepted_intent": INTENT,
        "accepted_state_hash": args.expected_lkg_sha256,
        "accepted_site_cid": "3" * 64, "accepted_intake_cid": "4" * 64,
        "accepted_revision": args.source_revision, "accepted_site_id": args.site_image_id,
        "accepted_intake_id": args.intake_image_id, "SOURCE_REVISION": args.source_revision,
        "EXPECTED_SITE_IMAGE_ID": args.site_image_id, "EXPECTED_INTAKE_IMAGE_ID": args.intake_image_id,
        "reconciliation_pending_sha": args.expected_pending_sha256, "STABILITY_SECONDS": "90",
        "initial_site_start": STAMP_SITE, "initial_intake_start": STAMP_INTAKE,
    }
    set_script(args, EMIT_ACCEPTED_PROOF + 'MODE="$1"\n' +
               "".join(f"{k}={shlex.quote(v)}\n" for k, v in assignments.items()) + "emit_accepted_proof\n")
    if mode == "commit-reconcile-stability":
        capture = runner._capture_qualification
        def simulated_elapsed(*a, **kw):
            stdout, stderr, _ = capture(*a, **kw)
            return stdout, stderr, 90.5
        monkeypatch.setattr(runner, "_capture_qualification", simulated_elapsed)
    result = runner._run(args)
    assert dict(line.split("=", 1) for line in result["stdout"].splitlines()) == fields
    assert result["authorizes_mutation"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["postaccepted-preflight", "commit-reconcile-preflight"])
@pytest.mark.parametrize("mismatch", [None, "script", "directory", "target"])
async def test_fixed_runner_cli_through_outer_transport(args, mode, mismatch):
    """Exercise both process boundaries and the independently bound receipt."""
    import sys

    from examples.mcp_server.mcp_infra.xloud_qualification_transport import (
        run_linked_qualification,
    )
    from examples.mcp_server.xloud_linked_proof import (
        ProofExpectation,
        ProofMode,
        ProofRejected,
        ReleasePair,
    )

    fields = prepare_proof(args, mode)
    set_script(args, shell_frame(fields))
    pair = ReleasePair(args.source_revision, args.site_image_id, args.intake_image_id)
    expected = ProofExpectation(
        ProofMode(mode), ATTEMPT, INTENT, args.expected_lkg_sha256, pair,
        ReleasePair("c" * 40, args.site_image_id, args.intake_image_id)
        if mismatch == "target" else pair,
        "3" * 64, "4" * 64,
        pending_sha256=None if mode == "postaccepted-preflight" else args.expected_pending_sha256,
    )
    state_dir = Path(args.state_dir)
    before = {p.name: p.read_bytes() for p in state_dir.iterdir()}
    kwargs = dict(
        expected=expected,
        expected_script_sha256="0" * 64 if mismatch == "script" else args.expected_script_sha256,
        expected_directory_identity="0:1" if mismatch == "directory" else args.expected_directory_identity,
        timeout=15,
    )
    argv = [sys.executable, str(Path(runner.__file__)), *cli_args(args)]
    if mismatch is None:
        proof = await run_linked_qualification(argv, **kwargs)
        assert proof.mode is ProofMode(mode)
        assert proof.stdout_sha256 == hashlib.sha256(frame(fields).encode()).hexdigest()
        assert proof.authorizes_mutation is False
    else:
        with pytest.raises(ProofRejected):
            await run_linked_qualification(argv, **kwargs)
    assert {p.name: p.read_bytes() for p in state_dir.iterdir()} == before


@pytest.mark.parametrize("mode", ["commit-reconcile-preflight", "commit-reconcile-stability"])
@pytest.mark.parametrize("prior", [None, "bad", "9" * 64])
def test_independent_prior_lkg_lease_required_before_child(args, mode, prior):
    fields = prepare_proof(args, mode)
    args.expected_prior_lkg_sha256 = prior
    marker = Path(args.state_dir) / "child-ran"
    set_script(args, f"touch {str(marker)!r}\n" + shell_frame(fields))
    with pytest.raises(ValueError, match="prior LKG lease"):
        runner._run(args)
    assert not marker.exists()


@pytest.mark.parametrize("mode", ["postaccepted-preflight", "commit-reconcile-preflight"])
@pytest.mark.parametrize("key,value", [
    ("SITE_IMAGE", "registry.example/site:wrong"),
    ("INTAKE_IMAGE", "registry.example/intake:wrong"),
    ("STABILITY_SECONDS", "120"),
])
def test_accepted_state_must_match_independent_ref_and_duration(args, mode, key, value):
    fields = prepare_proof(args, mode)
    path = Path(args.state_dir) / "lkg.state"
    data = dict(line.split("=", 1) for line in path.read_text().splitlines())
    data[key] = value
    # Deliberately update the hash lease. Matching bytes alone do not bind
    # these semantic fields to the independently accepted release intent.
    args.expected_lkg_sha256 = write_state(path, data)
    fields["accepted_lkg_sha256"] = args.expected_lkg_sha256
    if mode != "postaccepted-preflight" and key in {"SITE_IMAGE", "INTAKE_IMAGE"}:
        pending = Path(args.state_dir) / "pending.state"
        journal = dict(line.split("=", 1) for line in pending.read_text().splitlines())
        journal[key] = value
        args.expected_pending_sha256 = write_state(pending, journal)
        fields["pending_sha256"] = args.expected_pending_sha256
        setattr(args, key.lower(), value)
    marker = Path(args.state_dir) / "child-ran"
    set_script(args, f"touch {str(marker)!r}\n" + shell_frame(fields))
    with pytest.raises(ValueError, match="accepted release lease"):
        runner._run(args)
    assert not marker.exists()


def test_postaccepted_does_not_claim_prior_lkg_proof(args):
    fields = prepare_proof(args, "postaccepted-preflight")
    args.expected_prior_lkg_sha256 = "9" * 64
    marker = Path(args.state_dir) / "child-ran"
    set_script(args, f"touch {str(marker)!r}\n" + shell_frame(fields))
    with pytest.raises(ValueError, match="prior LKG lease"):
        runner._run(args)
    assert not marker.exists()


@pytest.mark.parametrize("prior", ["absent", "9" * 64])
def test_exact_prior_lkg_lease_allows_reconciliation_without_admission_env(args, prior):
    fields = prepare_proof(args, "commit-reconcile-preflight")
    pending = Path(args.state_dir) / "pending.state"
    journal = dict(line.split("=", 1) for line in pending.read_text().splitlines())
    journal["PREVIOUS_LKG_SHA256"] = prior
    args.expected_pending_sha256 = write_state(pending, journal)
    args.expected_prior_lkg_sha256 = prior
    fields["pending_sha256"] = args.expected_pending_sha256
    set_script(args, 'test -z "${XLOUD_EXPECTED_PRIOR_LKG_SHA256+x}" || exit 7\n' + shell_frame(fields))
    before = pending.read_bytes()
    result = runner._run(args)
    assert result["stdout"] == frame(fields)
    assert result["authorizes_mutation"] is False
    assert pending.read_bytes() == before


@pytest.mark.parametrize("field,value", [
    ("expected_accepted_site_ref", None),
    ("expected_accepted_site_ref", "-flag"),
    ("expected_accepted_intake_ref", "registry.example/site:release"),
    ("expected_accepted_intake_ref", "absent"),
    ("expected_accepted_stability_seconds", None),
    ("expected_accepted_stability_seconds", True),
    ("expected_accepted_stability_seconds", 301),
])
def test_malformed_accepted_release_lease_never_starts_child(args, field, value):
    fields = prepare_proof(args, "postaccepted-preflight")
    setattr(args, field, value)
    marker = Path(args.state_dir) / "child-ran"
    set_script(args, f"touch {str(marker)!r}\n" + shell_frame(fields))
    with pytest.raises(ValueError, match="accepted release lease"):
        runner._run(args)
    assert not marker.exists()


def test_postaccepted_helper_distinguishes_target_and_accepted_refs(args):
    fields = prepare_proof(args, "postaccepted-preflight")
    args.site_image = "registry.example/site:future"
    args.intake_image = "registry.example/intake:future"
    args.site_image_id = "sha256:" + "5" * 64
    args.intake_image_id = "sha256:" + "6" * 64
    args.source_revision = "f" * 40
    args.stability_seconds = 120
    fields.update(target_source_revision=args.source_revision, target_site_image_id=args.site_image_id,
                  target_intake_image_id=args.intake_image_id)
    set_script(args, shell_frame(fields))
    result = runner._run(args)
    assert result["stdout"] == frame(fields)
    assert result["authorizes_mutation"] is False
