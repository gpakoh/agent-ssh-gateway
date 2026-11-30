from __future__ import annotations

import argparse
import fcntl
import hashlib
import os
from pathlib import Path

import pytest

from scripts import xloud_deploy_contract_runner as runner

ATTEMPT = "12345678-1234-4234-8234-123456789abc"
SECRET = "synthetic-operator-credential"
REV = "a" * 40
SITE = "sha256:" + "1" * 64
INTAKE = "sha256:" + "2" * 64


def fields(kind: str, *, linked: bool = True) -> dict[str, str]:
    data = {
        "STATE_VERSION": ("2" if linked else "1") if kind == "lkg" else ("3" if linked else "2"),
        "SOURCE_REVISION": REV,
        "SITE_IMAGE": "registry.example/site:release",
        "INTAKE_IMAGE": "registry.example/intake:release",
        "SITE_IMAGE_ID": SITE,
        "INTAKE_IMAGE_ID": INTAKE,
    }
    if linked:
        data.update(DEPLOYMENT_ATTEMPT_ID=ATTEMPT, INTENT_SHA256="b" * 64)
    if kind == "lkg":
        data.update(SITE_CONTAINER_ID="3" * 64, INTAKE_CONTAINER_ID="4" * 64,
                    SITE_IPV4="192.0.2.149", STABILITY_SECONDS="90")
    else:
        data.update(PHASE="committing", PREVIOUS_LKG_SHA256="absent")
        for role in ("SITE", "INTAKE"):
            for suffix in ("CID", "REF", "IMAGE_ID"):
                data[f"PREVIOUS_{role}_{suffix}"] = "absent"
    return data


def write(path: Path, data: dict[str, str] | bytes) -> bytes:
    raw = data if isinstance(data, bytes) else "".join(f"{k}={v}\n" for k, v in data.items()).encode("ascii")
    path.write_bytes(raw)
    path.chmod(0o600)
    return raw


@pytest.fixture
def setup(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    script = tmp_path / "deploy.sh"
    script.write_text("exit 99\n")
    env = tmp_path / "operator.env"
    env.write_text(f"AUDIT_CONTROL_API_KEY={SECRET}\n")
    args = argparse.Namespace(
        mode="inspect-linked", source_root=str(tmp_path), operator_root=str(tmp_path),
        script=str(script), env_file=str(env), state_dir=str(state), source_revision=REV,
        site_image_id=SITE, intake_image_id=INTAKE, secret_fingerprint=runner._fingerprint(SECRET),
    )

    def no_exec(*args, **kwargs):
        pytest.fail("read-only observation must not invoke a subprocess")

    monkeypatch.setattr(runner.subprocess, "run", no_exec)
    return state, args


def test_linked_pair_exact_hashes(setup):
    state, args = setup
    raw_lkg = write(state / "lkg.state", fields("lkg"))
    raw_pending = write(state / "pending.state", fields("pending"))
    result = runner._run(args)
    assert result["version"] == 2
    assert result["authorizes_mutation"] is False
    assert result["scope"] == "locked_local_state_only"
    assert result["lkg"]["sha256"] == hashlib.sha256(raw_lkg).hexdigest()
    assert result["pending"]["sha256"] == hashlib.sha256(raw_pending).hexdigest()
    assert result["lkg"]["fields"]["DEPLOYMENT_ATTEMPT_ID"] == ATTEMPT
    assert result["pending"]["fields"]["PHASE"] == "committing"
    assert result["directory_identity"] == f"{state.stat().st_dev}:{state.stat().st_ino}"
    assert (state / "lkg.state").read_bytes() == raw_lkg
    assert (state / "pending.state").read_bytes() == raw_pending


def test_observed_absence(setup):
    state, args = setup
    result = runner._run(args)
    assert result["pending"] == result["lkg"] == {"state": "absent"}
    assert list(state.iterdir()) == []


@pytest.mark.parametrize("kind", ["lkg", "pending"])
def test_legacy_state_is_observed_without_inventing_linkage(setup, kind):
    state, args = setup
    raw = write(state / f"{kind}.state", fields(kind, linked=False))
    result = runner._run(args)[kind]
    assert result["sha256"] == hashlib.sha256(raw).hexdigest()
    assert "DEPLOYMENT_ATTEMPT_ID" not in result["fields"]


@pytest.mark.parametrize("kind", ["lkg", "pending"])
@pytest.mark.parametrize("corruption", ["duplicate", "unknown", "missing", "crlf", "nul", "no-lf", "nonascii", "oversized", "secret"])
def test_reject_invalid_state(setup, kind, corruption):
    state, args = setup
    data = fields(kind)
    raw = "".join(f"{k}={v}\n" for k, v in data.items()).encode("ascii")
    if corruption == "duplicate":
        raw += b"STATE_VERSION=2\n"
    elif corruption == "unknown":
        raw += b"UNKNOWN_KEY=value\n"
    elif corruption == "missing":
        raw = raw.replace(b"SOURCE_REVISION=" + REV.encode() + b"\n", b"")
    elif corruption == "crlf":
        raw = raw.replace(b"\n", b"\r\n")
    elif corruption == "nul":
        raw += b"\0"
    elif corruption == "no-lf":
        raw = raw[:-1]
    elif corruption == "nonascii":
        raw += b"\xff\n"
    elif corruption == "oversized":
        raw += b"x" * 16384
    else:
        raw = raw.replace(b"registry.example/site:release", SECRET.encode())
    write(state / f"{kind}.state", raw)
    with pytest.raises(ValueError) as exc:
        runner._run(args)
    assert SECRET not in str(exc.value)
    assert (state / f"{kind}.state").read_bytes() == raw


@pytest.mark.parametrize("kind,key,value", [
    ("lkg", "DEPLOYMENT_ATTEMPT_ID", "12345678-1234-1234-8234-123456789abc"),
    ("lkg", "INTENT_SHA256", "G" * 64),
    ("lkg", "SITE_CONTAINER_ID", "4" * 64),
    ("lkg", "SITE_IPV4", "999.0.0.1"),
    ("lkg", "STABILITY_SECONDS", "89"),
    ("lkg", "STABILITY_SECONDS", "090"),
    ("lkg", "STABILITY_SECONDS", "301"),
    ("pending", "PHASE", "unknown"),
    ("pending", "PREVIOUS_LKG_SHA256", "bad"),
    ("pending", "PREVIOUS_SITE_IMAGE_ID", SITE),
    ("pending", "SITE_IMAGE_ID", INTAKE),
    ("pending", "SITE_IMAGE", "-flag"),
])
def test_invalid_typed_field(setup, kind, key, value):
    state, args = setup
    data = fields(kind)
    data[key] = value
    write(state / f"{kind}.state", data)
    with pytest.raises(ValueError):
        runner._run(args)


@pytest.mark.parametrize("kind", ["lkg", "pending"])
@pytest.mark.parametrize("filetype", ["symlink", "dangling", "hardlink", "directory", "fifo", "wrong-mode"])
def test_untrusted_file_rejected(setup, kind, filetype):
    state, args = setup
    path = state / f"{kind}.state"
    other = state.parent / "other"
    if filetype == "symlink":
        write(other, fields(kind))
        path.symlink_to(other)
    elif filetype == "dangling":
        path.symlink_to(other)
    elif filetype == "hardlink":
        write(other, fields(kind))
        os.link(other, path)
    elif filetype == "directory":
        path.mkdir(mode=0o700)
    elif filetype == "fifo":
        os.mkfifo(path, mode=0o600)
    else:
        write(path, fields(kind))
        path.chmod(0o644)
    with pytest.raises(ValueError):
        runner._run(args)
    assert path.is_symlink() or path.exists()


def test_exclusive_writer_lock_blocks_observation(setup):
    state, args = setup
    fd = os.open(state, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(ValueError, match="locked"):
            runner._run(args)
    finally:
        os.close(fd)
    assert runner._run(args)["pending"] == {"state": "absent"}


@pytest.mark.parametrize("case", ["symlink", "wrong-mode", "missing", "relative"])
def test_untrusted_directory(setup, case):
    state, args = setup
    if case == "symlink":
        link = state.parent / "link"
        link.symlink_to(state, target_is_directory=True)
        args.state_dir = str(link)
    elif case == "wrong-mode":
        state.chmod(0o755)
    elif case == "missing":
        args.state_dir = str(state / "missing")
    else:
        args.state_dir = "relative"
    with pytest.raises(ValueError):
        runner._run(args)


@pytest.mark.parametrize("change", ["new-pending", "replace-lkg", "swap-dir"])
def test_changed_snapshot_refused(setup, monkeypatch, change):
    state, args = setup
    data = fields("lkg")
    write(state / "lkg.state", data)
    original = runner._read_locked_state
    count = 0

    def read(*args, **kwargs):
        nonlocal count
        result = original(*args, **kwargs)
        count += 1
        if count == 2:
            if change == "new-pending":
                write(state / "pending.state", fields("pending"))
            elif change == "replace-lkg":
                data["INTENT_SHA256"] = "f" * 64
                write(state / "temp", data)
                (state / "temp").replace(state / "lkg.state")
            else:
                state.rename(state.parent / "old")
                state.mkdir(mode=0o700)
        return result

    monkeypatch.setattr(runner, "_read_locked_state", read)
    with pytest.raises(ValueError, match="changed"):
        runner._run(args)


def test_legacy_inspect_response_unchanged(setup):
    state, args = setup
    data = fields("lkg", linked=False)
    write(state / "lkg.state", data)
    args.mode = "inspect"
    args.site_image = "registry.example/site:release"
    args.intake_image = "registry.example/intake:release"
    args.stability_seconds = 90
    assert runner._run(args) == {
        "version": 1, "mode": "inspect", "exit_code": 0, "timed_out": False,
        "pending_exists": False, "lkg_exists": True, "failed_exists": False,
        "pending": {}, "lkg": {}, "failed": {}, "stdout_tail": [], "stderr_tail": [],
    }
