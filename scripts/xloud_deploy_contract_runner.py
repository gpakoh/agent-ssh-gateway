#!/usr/bin/env python3
"""Fixed helper for the governed XLOUD two-role production rollout.

The MCP adapter binds all public inputs before launching this helper.  The
Site Audit control credential is read only here from the operator-owned env
file and is passed to deploy-xloud.sh through the child environment; plaintext
never appears in Docker argv, helper output, confirmation metadata or deploy
state.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import selectors
import signal
import stat
import subprocess
import time
from datetime import datetime
from pathlib import Path

SHA_RE = re.compile(r"^[0-9a-f]{40}$")
IMAGE_ID_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
FINGERPRINT_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
SAFE_STATE_KEYS = frozenset(
    {
        "STATE_VERSION",
        "SOURCE_REVISION",
        "SITE_IMAGE",
        "INTAKE_IMAGE",
        "SITE_IMAGE_ID",
        "INTAKE_IMAGE_ID",
        "SITE_CONTAINER_ID",
        "INTAKE_CONTAINER_ID",
        "SITE_IPV4",
        "STABILITY_SECONDS",
        "PREVIOUS_SITE_CID",
        "PREVIOUS_INTAKE_CID",
        "PREVIOUS_SITE_REF",
        "PREVIOUS_INTAKE_REF",
        "PREVIOUS_SITE_IMAGE_ID",
        "PREVIOUS_INTAKE_IMAGE_ID",
    }
)


def _regular_file(path: Path, *, label: str) -> Path:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise ValueError(f"{label} must be a regular non-symlink file")
    return path.resolve(strict=True)


def _under(root: Path, path: Path, *, label: str) -> Path:
    root = root.resolve(strict=True)
    path = _regular_file(path, label=label)
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"{label} must stay under its approved root") from exc
    return path


def _read_env_value(path: Path, key: str) -> str:
    if path.stat().st_size > 256 * 1024:
        raise ValueError("operator env file is unexpectedly large")
    found: str | None = None
    for raw in path.read_text(encoding="utf-8").splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        lhs, rhs = stripped.split("=", 1)
        if lhs.strip() != key:
            continue
        value = rhs.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        if found is not None:
            raise ValueError(f"duplicate {key} entry in operator env")
        found = value
    if found is None or not found:
        raise ValueError(f"{key} is missing from operator env")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in found):
        raise ValueError(f"{key} contains a control character")
    return found


def _fingerprint(value: str) -> str:
    return "sha256:" + hashlib.sha256(value.encode("utf-8")).hexdigest()


def _parse_state(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    path = _regular_file(path, label="deploy state")
    if path.stat().st_size > 64 * 1024:
        raise ValueError("deploy state is unexpectedly large")
    result: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        if not raw or "=" not in raw:
            continue
        key, value = raw.split("=", 1)
        if key not in SAFE_STATE_KEYS:
            continue
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
            raise ValueError("deploy state contains a control character")
        result[key] = value
    return result


# Linked observations use the same directory-inode lock as deploy-xloud.sh.
# A snapshot is evidence about local files, not the Docker daemon or a permit.
_STATE_LIMIT = 16384
_STATE_LINE = re.compile(r"([A-Z][A-Z0-9_]*)=([A-Za-z0-9_./:@+-]+)")
_STATE_SHA256 = re.compile(r"[0-9a-f]{64}")
_STATE_ATTEMPT = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_STATE_COMMON = frozenset({
    "STATE_VERSION", "SOURCE_REVISION", "SITE_IMAGE", "INTAKE_IMAGE",
    "SITE_IMAGE_ID", "INTAKE_IMAGE_ID",
})
_STATE_LINK = frozenset({"DEPLOYMENT_ATTEMPT_ID", "INTENT_SHA256"})
_STATE_LKG = frozenset({"SITE_CONTAINER_ID", "INTAKE_CONTAINER_ID", "SITE_IPV4", "STABILITY_SECONDS"})
_STATE_PREVIOUS = frozenset(
    f"PREVIOUS_{role}_{suffix}" for role in ("SITE", "INTAKE")
    for suffix in ("CID", "REF", "IMAGE_ID")
)


def _strict_state_fields(raw: bytes, *, kind: str, secret: str) -> dict[str, str]:
    if not raw or len(raw) > _STATE_LIMIT or not raw.endswith(b"\n"):
        raise ValueError("invalid state framing")
    if secret and secret.encode("utf-8") in raw:
        raise ValueError("credential present in deploy state")
    fields: dict[str, str] = {}
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError as exc:
        raise ValueError("invalid state encoding") from exc
    for line in text[:-1].split("\n"):
        match = _STATE_LINE.fullmatch(line)
        if match is None or match[1] in fields:
            raise ValueError("malformed or duplicate state field")
        fields[match[1]] = match[2]
    version = fields.get("STATE_VERSION")
    expected = _STATE_COMMON
    if kind == "lkg" and version in {"1", "2"}:
        expected |= _STATE_LKG
        linked = version == "2"
    elif kind == "pending" and version in {"1", "2", "3"}:
        expected |= _STATE_PREVIOUS
        if version != "1":
            expected |= {"PHASE", "PREVIOUS_LKG_SHA256"}
        linked = version == "3"
    else:
        raise ValueError("unsupported state schema")
    if linked:
        expected |= _STATE_LINK
    if fields.keys() != expected:
        raise ValueError("unexpected state fields")
    if linked and (not _STATE_ATTEMPT.fullmatch(fields["DEPLOYMENT_ATTEMPT_ID"])
                   or not _STATE_SHA256.fullmatch(fields["INTENT_SHA256"])):
        raise ValueError("invalid linked identity")
    if not SHA_RE.fullmatch(fields["SOURCE_REVISION"]):
        raise ValueError("invalid source revision")
    for role in ("SITE", "INTAKE"):
        if (not IMAGE_ID_RE.fullmatch(fields[f"{role}_IMAGE_ID"])
                or fields[f"{role}_IMAGE"].startswith("-") or fields[f"{role}_IMAGE"] == "absent"):
            raise ValueError("invalid target image")
    if fields["SITE_IMAGE_ID"] == fields["INTAKE_IMAGE_ID"]:
        raise ValueError("identical role images")
    if kind == "lkg":
        site, intake = fields["SITE_CONTAINER_ID"], fields["INTAKE_CONTAINER_ID"]
        if not _STATE_SHA256.fullmatch(site) or not _STATE_SHA256.fullmatch(intake) or site == intake:
            raise ValueError("invalid role containers")
        try:
            ipaddress.IPv4Address(fields["SITE_IPV4"])
        except ValueError as exc:
            raise ValueError("invalid site IPv4") from exc
        duration = fields["STABILITY_SECONDS"]
        if not re.fullmatch(r"[0-9]{1,9}", duration) or int(duration) < 90:
            raise ValueError("invalid state duration")
        if linked and (duration.startswith("0") or int(duration) > 300):
            raise ValueError("invalid linked duration")
    else:
        if version != "1" and (fields["PHASE"] not in {"prepared", "committing"}
                or (fields["PREVIOUS_LKG_SHA256"] != "absent"
                    and not _STATE_SHA256.fullmatch(fields["PREVIOUS_LKG_SHA256"]))):
            raise ValueError("invalid pending phase or prior digest")
        for role in ("SITE", "INTAKE"):
            cid, ref, image = (fields[f"PREVIOUS_{role}_{suffix}"] for suffix in ("CID", "REF", "IMAGE_ID"))
            if cid == "absent":
                if ref != "absent" or image != "absent":
                    raise ValueError("inconsistent absent role")
            elif (not _STATE_SHA256.fullmatch(cid) or ref.startswith("-") or ref == "absent"
                  or not IMAGE_ID_RE.fullmatch(image)):
                raise ValueError("invalid previous role")
        if fields["PREVIOUS_SITE_CID"] == "absent" and fields["PREVIOUS_INTAKE_CID"] != "absent":
            raise ValueError("inconsistent previous pair")
    return fields


def _state_identity(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid,
            info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _read_locked_state(directory_fd: int, name: str, *, kind: str, secret: str) -> tuple[dict[str, object], tuple[int, ...] | None]:
    try:
        before = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    except FileNotFoundError:
        return {"state": "absent"}, None
    if (not stat.S_ISREG(before.st_mode) or stat.S_IMODE(before.st_mode) != 0o600
            or before.st_nlink != 1 or before.st_size > _STATE_LIMIT):
        raise ValueError("untrusted deploy state file")
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory_fd)
    with os.fdopen(fd, "rb") as stream:
        identity = _state_identity(before)
        if _state_identity(os.fstat(stream.fileno())) != identity:
            raise ValueError("deploy state changed before read")
        raw = stream.read(_STATE_LIMIT + 1)
        if (len(raw) != before.st_size or _state_identity(os.fstat(stream.fileno())) != identity
                or _state_identity(os.stat(name, dir_fd=directory_fd, follow_symlinks=False)) != identity):
            raise ValueError("deploy state changed during read")
    fields = _strict_state_fields(raw, kind=kind, secret=secret)
    return {"state": "present", "sha256": hashlib.sha256(raw).hexdigest(), "fields": fields}, identity


def _observe_linked_state(path: Path, *, secret: str) -> dict[str, object]:
    # Do not resolve away a symlink before validating the supplied path.
    if not path.is_absolute():
        raise ValueError("state directory must be absolute")
    try:
        before = path.lstat()
        if not stat.S_ISDIR(before.st_mode) or stat.S_IMODE(before.st_mode) != 0o700:
            raise ValueError("untrusted state directory")
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            identity = _state_identity(before)
            if _state_identity(os.fstat(fd)) != identity or _state_identity(path.lstat()) != identity:
                raise ValueError("state directory changed during lock acquisition")
            lkg = _read_locked_state(fd, "lkg.state", kind="lkg", secret=secret)
            pending = _read_locked_state(fd, "pending.state", kind="pending", secret=secret)
            if (lkg != _read_locked_state(fd, "lkg.state", kind="lkg", secret=secret)
                    or pending != _read_locked_state(fd, "pending.state", kind="pending", secret=secret)
                    or _state_identity(os.fstat(fd)) != identity or _state_identity(path.lstat()) != identity):
                raise ValueError("state snapshot changed during observation")
            return {
                "version": 2, "mode": "inspect-linked", "scope": "locked_local_state_only",
                "authorizes_mutation": False, "directory_identity": f"{before.st_dev}:{before.st_ino}",
                "lkg": lkg[0], "pending": pending[0],
            }
        finally:
            os.close(fd)
    except OSError as exc:
        raise ValueError("state observation unavailable or locked") from exc


# Until a durable linked dispatcher is wired, the only added child modes
# are qualifications. Never let ambient environment opt a legacy call into
# a different admission or reconciliation protocol.
_LINKED_ENV = frozenset({
    "XLOUD_DEPLOYMENT_ATTEMPT_ID", "XLOUD_INTENT_SHA256", "XLOUD_EXPECTED_PRIOR_LKG_SHA256",
    "XLOUD_EXPECTED_ACCEPTED_LKG_SHA256", "XLOUD_EXPECTED_PENDING_SHA256",
})
_LINKED_PROOF_MODES = frozenset({
    "postaccepted-preflight", "commit-reconcile-preflight", "commit-reconcile-stability",
})
_PROOF_STDOUT_LIMIT = 4096
_PROOF_STDERR_LIMIT = 16384
_PROOF_IMAGE_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}")
_PROOF_STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?Z")


def _capture_qualification(
    script: Path, mode: str, *, cwd: Path, env: dict[str, str], timeout: float,
) -> tuple[bytes, bytes, float]:
    """Capture complete bounded bytes of an owned read-only child invocation.

    No shell interpolation, no partial stdout success, no unbounded communicate.
    A local timeout/overflow is not evidence that external work terminated.
    This helper must not be used for a mutating deployment or recovery.
    """
    if mode not in _LINKED_PROOF_MODES:
        raise ValueError("qualification mode required")
    started = time.monotonic()
    deadline = started + timeout
    process = subprocess.Popen(
        ["/bin/sh", str(script), mode], cwd=cwd, env=env,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        start_new_session=True,
    )
    stdout, stderr = bytearray(), bytearray()
    try:
        with selectors.DefaultSelector() as selector:
            assert process.stdout is not None and process.stderr is not None
            selector.register(process.stdout, selectors.EVENT_READ, (stdout, _PROOF_STDOUT_LIMIT))
            selector.register(process.stderr, selectors.EVENT_READ, (stderr, _PROOF_STDERR_LIMIT))
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ValueError("qualification deadline exceeded")
                events = selector.select(remaining)
                if not events:
                    raise ValueError("qualification deadline exceeded")
                for key, _ in events:
                    buffer, limit = key.data
                    chunk = os.read(key.fd, min(8192, limit + 1 - len(buffer)))
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    buffer.extend(chunk)
                    if len(buffer) > limit:
                        raise ValueError("qualification output exceeds bound")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError("qualification deadline exceeded")
        try:
            code = process.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            raise ValueError("qualification deadline exceeded") from None
        if code != 0:
            raise ValueError("qualification did not succeed")
        elapsed = time.monotonic() - started
        if elapsed > timeout:
            raise ValueError("qualification deadline exceeded")
        return bytes(stdout), bytes(stderr), elapsed
    finally:
        # If wait has not reaped the process, its group ID still belongs to
        # this invocation. Includes descendants holding our pipe descriptors.
        if process.returncode is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass  # Outcome remains unknown; no proof is published.
        if process.stdout is not None:
            process.stdout.close()
        if process.stderr is not None:
            process.stderr.close()


def _proof_script_digest(script: Path) -> str:
    # Source is mounted read-only in the existing helper. This is an exact
    # before/after observation, not an atomic execution fence against host writers.
    with script.open("rb") as stream:
        raw = stream.read(256 * 1024 + 1)
    if len(raw) > 256 * 1024:
        raise ValueError("qualification script exceeds bound")
    return hashlib.sha256(raw).hexdigest()


def _proof_fields(args: argparse.Namespace, snapshot: dict[str, object]) -> dict[str, str]:
    # This independent expectation comes from the caller's leases and the
    # locked local receipt, never from the child's stdout.
    lkg = snapshot["lkg"]
    pending = snapshot["pending"]
    if not isinstance(lkg, dict) or not isinstance(pending, dict):
        raise ValueError("qualification state observation invalid")
    if (snapshot["directory_identity"] != args.expected_directory_identity
            or lkg.get("sha256") != args.expected_lkg_sha256):
        raise ValueError("qualification state lease mismatch")
    accepted = lkg.get("fields", {})
    if (accepted.get("STATE_VERSION") != "2"
            or accepted.get("DEPLOYMENT_ATTEMPT_ID") != args.expected_deployment_attempt_id
            or accepted.get("INTENT_SHA256") != args.expected_intent_sha256):
        raise ValueError("linked accepted state required")
    if (accepted.get("SITE_IMAGE") != args.expected_accepted_site_ref
            or accepted.get("INTAKE_IMAGE") != args.expected_accepted_intake_ref
            or accepted.get("STABILITY_SECONDS") != str(args.expected_accepted_stability_seconds)):
        raise ValueError("accepted release lease mismatch")
    fields = {
        "status": "postaccepted_preflight_ok",
        "scope": "local_state_and_image_identity_only",
        "deployment_attempt_id": accepted["DEPLOYMENT_ATTEMPT_ID"],
        "intent_sha256": accepted["INTENT_SHA256"],
        "accepted_lkg_sha256": lkg["sha256"],
        "accepted_site_container_id": accepted["SITE_CONTAINER_ID"],
        "accepted_intake_container_id": accepted["INTAKE_CONTAINER_ID"],
        "accepted_source_revision": accepted["SOURCE_REVISION"],
        "accepted_site_image_id": accepted["SITE_IMAGE_ID"],
        "accepted_intake_image_id": accepted["INTAKE_IMAGE_ID"],
        "target_source_revision": args.source_revision,
        "target_site_image_id": args.site_image_id,
        "target_intake_image_id": args.intake_image_id,
    }
    if args.mode == "postaccepted-preflight":
        if args.expected_pending_sha256 != "absent" or pending != {"state": "absent"}:
            raise ValueError("qualification pending absence not verified")
    else:
        journal = pending.get("fields", {})
        if (pending.get("sha256") != args.expected_pending_sha256
                or journal.get("STATE_VERSION") != "3" or journal.get("PHASE") != "committing"
                or journal.get("PREVIOUS_LKG_SHA256") == lkg["sha256"]):
            raise ValueError("linked committing journal required")
        if journal.get("PREVIOUS_LKG_SHA256") != args.expected_prior_lkg_sha256:
            raise ValueError("prior LKG lease mismatch")
        for key in ("DEPLOYMENT_ATTEMPT_ID", "INTENT_SHA256", "SOURCE_REVISION", "SITE_IMAGE",
                    "INTAKE_IMAGE", "SITE_IMAGE_ID", "INTAKE_IMAGE_ID"):
            if journal.get(key) != accepted[key]:
                raise ValueError("linked committing state differs from accepted state")
        for key, value in (("SOURCE_REVISION", args.source_revision), ("SITE_IMAGE", args.site_image),
                           ("INTAKE_IMAGE", args.intake_image), ("SITE_IMAGE_ID", args.site_image_id),
                           ("INTAKE_IMAGE_ID", args.intake_image_id)):
            if accepted[key] != value:
                raise ValueError("linked committing state differs from requested target")
        fields.update(status="commit_reconciliation_preflight_ok", pending_sha256=pending["sha256"])
    if args.mode == "commit-reconcile-stability":
        for stamp in (args.expected_site_started_at, args.expected_intake_started_at):
            if not isinstance(stamp, str) or not _PROOF_STAMP.fullmatch(stamp) or stamp.startswith("0001-"):
                raise ValueError("invalid expected process generation")
            try:
                datetime.fromisoformat(stamp[:19])
            except ValueError:
                raise ValueError("invalid expected process generation") from None
        fields.update(status="commit_reconciliation_stability_ok", scope="local_stability_and_route_only",
                      stability_seconds=str(args.stability_seconds), site_started_at=args.expected_site_started_at,
                      intake_started_at=args.expected_intake_started_at)
    elif args.expected_site_started_at is not None or args.expected_intake_started_at is not None:
        raise ValueError("unexpected process generation lease")
    return fields


def _run_linked_qualification(
    args: argparse.Namespace, *, script: Path, source_root: Path, state_dir: Path,
    child_env: dict[str, str], secret: str,
) -> dict[str, object]:
    # This is intentionally not exposed by the existing DockerClient mode
    # allowlist. The caller must bind the exact dispatch/daemon/volume leases
    # independently before exposing it; no stdout here authorizes a write.
    if (not isinstance(args.expected_script_sha256, str)
            or not _STATE_SHA256.fullmatch(args.expected_script_sha256)
            or not isinstance(args.expected_deployment_attempt_id, str)
            or not _STATE_ATTEMPT.fullmatch(args.expected_deployment_attempt_id)
            or not isinstance(args.expected_intent_sha256, str)
            or not _STATE_SHA256.fullmatch(args.expected_intent_sha256)
            or not isinstance(args.expected_lkg_sha256, str)
            or not _STATE_SHA256.fullmatch(args.expected_lkg_sha256)
            or not isinstance(args.expected_directory_identity, str)
            or not re.fullmatch(r"[0-9]+:[0-9]+", args.expected_directory_identity)
            or not isinstance(args.expected_pending_sha256, str)
            or not (args.expected_pending_sha256 == "absent" or _STATE_SHA256.fullmatch(args.expected_pending_sha256))
            or type(args.stability_seconds) is not int or not 90 <= args.stability_seconds <= 300):
        raise ValueError("qualification requires exact leases")
    for ref in (args.expected_accepted_site_ref, args.expected_accepted_intake_ref):
        if not isinstance(ref, str) or not _PROOF_IMAGE_REF.fullmatch(ref) or ref == "absent":
            raise ValueError("invalid accepted release lease")
    if (args.expected_accepted_site_ref == args.expected_accepted_intake_ref
            or type(args.expected_accepted_stability_seconds) is not int
            or not 90 <= args.expected_accepted_stability_seconds <= 300):
        raise ValueError("invalid accepted release lease")
    prior = args.expected_prior_lkg_sha256
    if args.mode == "postaccepted-preflight":
        if prior is not None:
            raise ValueError("unexpected prior LKG lease")
    elif (not isinstance(prior, str)
          or not (prior == "absent" or _STATE_SHA256.fullmatch(prior))
          or prior == args.expected_lkg_sha256):
        raise ValueError("invalid prior LKG lease")
    if _proof_script_digest(script) != args.expected_script_sha256:
        raise ValueError("qualification script lease mismatch")
    before = _observe_linked_state(state_dir, secret=secret)
    expected = _proof_fields(args, before)
    child_env["XLOUD_EXPECTED_ACCEPTED_LKG_SHA256"] = args.expected_lkg_sha256
    if args.mode != "postaccepted-preflight":
        child_env["XLOUD_EXPECTED_PENDING_SHA256"] = args.expected_pending_sha256
    timeout = max(30, min(int(args.timeout), 900))
    stdout, stderr, elapsed = _capture_qualification(
        script, args.mode, cwd=source_root, env=child_env, timeout=timeout,
    )
    secret_bytes = secret.encode("utf-8")
    if secret_bytes in stdout or secret_bytes in stderr:
        raise ValueError("credential present in qualification output")
    try:
        text = stdout.decode("ascii")
    except UnicodeDecodeError:
        raise ValueError("invalid qualification encoding") from None
    if not text.endswith("\n"):
        raise ValueError("invalid qualification framing")
    observed: dict[str, str] = {}
    for line in text[:-1].split("\n"):
        key, sep, value = line.partition("=")
        if not sep or key in observed or key not in expected or value != expected[key]:
            raise ValueError("qualification output differs from expected proof")
        observed[key] = value
    if observed != expected:
        raise ValueError("incomplete qualification proof")
    if args.mode == "commit-reconcile-stability" and elapsed < args.stability_seconds:
        raise ValueError("qualification stability duration insufficient")
    if (_proof_script_digest(script) != args.expected_script_sha256
            or _observe_linked_state(state_dir, secret=secret) != before):
        raise ValueError("qualification lease changed during execution")
    return {
        "version": 2, "mode": args.mode, "scope": "bounded_linked_qualification_only",
        "authorizes_mutation": False, "exit_code": 0, "truncated": False,
        "elapsed_seconds": elapsed, "stdout": text, "stdout_sha256": hashlib.sha256(stdout).hexdigest(),
        "directory_identity": before["directory_identity"], "script_sha256": args.expected_script_sha256,
    }


def _tail(text: str, secret: str, *, lines: int = 80) -> list[str]:
    redacted = text.replace(secret, "<redacted>") if secret else text
    return redacted.splitlines()[-lines:]


def _run(args: argparse.Namespace) -> dict[str, object]:
    source_root = Path(args.source_root).resolve(strict=True)
    operator_root = Path(args.operator_root).resolve(strict=True)
    script = _under(source_root, Path(args.script), label="deploy script")
    env_file = _under(operator_root, Path(args.env_file), label="operator env file")
    state_dir = Path(args.state_dir)
    if args.mode != "inspect-linked" and args.mode not in _LINKED_PROOF_MODES:
        state_dir = state_dir.resolve(strict=True)
        if not state_dir.is_dir() or state_dir.is_symlink():
            raise ValueError("deploy state directory must be a real directory")

    if not SHA_RE.fullmatch(args.source_revision):
        raise ValueError("source revision must be exact lowercase 40-hex")
    if not IMAGE_ID_RE.fullmatch(args.site_image_id) or not IMAGE_ID_RE.fullmatch(
        args.intake_image_id
    ):
        raise ValueError("image IDs must be exact sha256 IDs")
    if args.site_image_id == args.intake_image_id:
        raise ValueError("site and intake image IDs must differ")
    if not FINGERPRINT_RE.fullmatch(args.secret_fingerprint):
        raise ValueError("secret fingerprint is invalid")
    if args.mode not in {"inspect", "inspect-linked", "preflight", "deploy", "recover"} | _LINKED_PROOF_MODES:
        raise ValueError("mode is invalid")

    secret = _read_env_value(env_file, "AUDIT_CONTROL_API_KEY")
    if _fingerprint(secret) != args.secret_fingerprint:
        raise ValueError("operator audit credential changed after confirmation")

    if args.mode == "inspect-linked":
        return _observe_linked_state(state_dir, secret=secret)

    child_env = dict(os.environ)
    if args.mode != "inspect" and _LINKED_ENV.intersection(child_env):
        raise ValueError("unbound linked deployment environment")
    child_env.update(
        {
            "XLOUD_SOURCE_REVISION": args.source_revision,
            "XLOUD_SITE_IMAGE": args.site_image,
            "XLOUD_INTAKE_IMAGE": args.intake_image,
            "XLOUD_EXPECTED_SITE_IMAGE_ID": args.site_image_id,
            "XLOUD_EXPECTED_INTAKE_IMAGE_ID": args.intake_image_id,
            "XLOUD_DEPLOY_STATE_DIR": str(state_dir),
            "XLOUD_STABILITY_SECONDS": str(args.stability_seconds),
            "XLOUD_AUDIT_CONTROL_API_KEY": secret,
        }
    )
    if args.mode in _LINKED_PROOF_MODES:
        return _run_linked_qualification(
            args, script=script, source_root=source_root, state_dir=state_dir, child_env=child_env, secret=secret,
        )
    # Inspect is read-only: no shell script, Docker or Compose invocation.
    if args.mode == "inspect":
        return {
            "version": 1,
            "mode": "inspect",
            "exit_code": 0,
            "timed_out": False,
            "pending_exists": (state_dir / "pending.state").exists(),
            "lkg_exists": (state_dir / "lkg.state").exists(),
            "failed_exists": (state_dir / "last-failed.state").exists(),
            "pending": _parse_state(state_dir / "pending.state"),
            "lkg": {},
            "failed": {},
            "stdout_tail": [],
            "stderr_tail": [],
        }
    timeout = max(30, min(int(args.timeout), 900))
    timed_out = False
    try:
        completed = subprocess.run(
            ["/bin/sh", str(script), args.mode],
            cwd=str(source_root),
            env=child_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        exit_code = int(completed.returncode)
        stdout = completed.stdout or ""
        stderr = completed.stderr or ""
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        exit_code = 124
        stdout = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        stderr = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")

    payload: dict[str, object] = {
        "version": 1,
        "mode": args.mode,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "pending_exists": (state_dir / "pending.state").exists(),
        "lkg_exists": (state_dir / "lkg.state").exists(),
        "failed_exists": (state_dir / "last-failed.state").exists(),
        "lkg": _parse_state(state_dir / "lkg.state"),
        "pending": _parse_state(state_dir / "pending.state"),
        "failed": _parse_state(state_dir / "last-failed.state"),
        "stdout_tail": _tail(stdout, secret),
        "stderr_tail": _tail(stderr, secret),
    }
    return payload


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", required=True)
    parser.add_argument("--script", required=True)
    parser.add_argument("--source-root", required=True)
    parser.add_argument("--operator-root", required=True)
    parser.add_argument("--env-file", required=True)
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--site-image", required=True)
    parser.add_argument("--intake-image", required=True)
    parser.add_argument("--site-image-id", required=True)
    parser.add_argument("--intake-image-id", required=True)
    parser.add_argument("--source-revision", required=True)
    parser.add_argument("--secret-fingerprint", required=True)
    parser.add_argument("--stability-seconds", type=int, default=90)
    parser.add_argument("--timeout", type=int, default=660)
    parser.add_argument("--expected-script-sha256")
    parser.add_argument("--expected-deployment-attempt-id")
    parser.add_argument("--expected-intent-sha256")
    parser.add_argument("--expected-lkg-sha256")
    parser.add_argument("--expected-prior-lkg-sha256")
    parser.add_argument("--expected-accepted-site-ref")
    parser.add_argument("--expected-accepted-intake-ref")
    parser.add_argument("--expected-accepted-stability-seconds", type=int)
    parser.add_argument("--expected-pending-sha256")
    parser.add_argument("--expected-directory-identity")
    parser.add_argument("--expected-site-started-at")
    parser.add_argument("--expected-intake-started-at")
    return parser


def main() -> int:
    try:
        payload = _run(_parser().parse_args())
    except Exception as exc:  # noqa: BLE001 - fixed helper boundary
        print(json.dumps({"version": 1, "error": str(exc)}, sort_keys=True))
        return 2
    print(json.dumps(payload, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
