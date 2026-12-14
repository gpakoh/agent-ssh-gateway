"""Select an exact locally available base for disposable wheelhouse qualification.

PR qualification observes the admitted LKG and both healthy SSHD executors;
manual qualification requires an explicit digest. Neither observation grants
activation authority, and the immutable selected base may cease to be live
after selection. Activation independently checks the current release.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable

from scripts import deploy_state

REPOSITORY = "192.168.1.103:3005/gpakoh/ssh-gateway-sshd"
STATE_DIR = "/deploy/web-ssh-gateway-state"
DIGEST = re.compile(r"[0-9a-f]{64}")
SHA = re.compile(r"[0-9a-f]{40}")
ID = re.compile(r"sha256:[0-9a-f]{64}")
SERVICES = ("ssh-gateway-sshd", "ssh-gateway-agent-sshd")


def _read_state() -> dict[str, str]:
    fd = deploy_state._directory(STATE_DIR)
    try:
        state = deploy_state._read(fd)
    finally:
        os.close(fd)
    if state is None:
        raise ValueError("admitted deployment receipt required")
    return state


def _run(argv: list[str]) -> str:
    result = subprocess.run(
        argv, stdin=subprocess.DEVNULL, capture_output=True,
        text=True, timeout=30, check=True,
    )
    if result.stderr:
        raise ValueError("unexpected Docker diagnostic")
    return result.stdout.strip()


def _base_from_state(state: dict[str, str]) -> str:
    base = state["sshd_image"]
    prefix = REPOSITORY + "@sha256:"
    if (
        not SHA.fullmatch(state["deploy_sha"])
        or not base.startswith(prefix)
        or not DIGEST.fullmatch(base[len(prefix):])
    ):
        raise ValueError("invalid admitted SSHD reference")
    return base


def _local_image_id(run: Callable[[list[str]], str], base: str) -> str:
    value = run(["docker", "image", "inspect", "--format", "{{.Id}} {{json .RepoDigests}}", base])
    image_id, sep, raw = value.partition(" ")
    if not sep or not ID.fullmatch(image_id):
        raise ValueError("unverified local base image ID")
    digests = json.loads(raw)
    if not isinstance(digests, list) or base not in digests or any(
        not isinstance(item, str) for item in digests
    ):
        raise ValueError("unverified local registry digest")
    return image_id


def _snapshot(run: Callable[[list[str]], str], base: str, image_id: str) -> tuple[str, ...]:
    rows = run([
        "docker", "container", "inspect", "--format",
        "{{.Name}} {{.Id}} {{.Image}} {{.Config.Image}} {{.State.Status}} {{.State.Health.Status}}",
        *SERVICES,
    ]).splitlines()
    if len(rows) != len(SERVICES):
        raise ValueError("incomplete live executor observation")
    generations = []
    for name, row in zip(SERVICES, rows, strict=True):
        fields = row.split()
        if (
            len(fields) != 6 or fields[0] != "/" + name
            or not DIGEST.fullmatch(fields[1])
            or fields[2:] != [image_id, base, "running", "healthy"]
        ):
            raise ValueError("live executor differs from admitted base")
        generations.append(fields[1])
    if len(set(generations)) != len(SERVICES):
        raise ValueError("duplicate executor generation")
    return tuple(generations)


def select_base(
    event: str, digest: str, *,
    read_state: Callable[[], dict[str, str]] = _read_state,
    run: Callable[[list[str]], str] = _run,
) -> str:
    if event == "workflow_dispatch":
        if not DIGEST.fullmatch(digest):
            raise ValueError("explicit immutable base digest required")
        base = REPOSITORY + "@sha256:" + digest
        _local_image_id(run, base)
        return base
    if event != "pull_request" or digest:
        raise ValueError("invalid qualification event or unexpected base input")
    state = read_state()
    base = _base_from_state(state)
    image_id = _local_image_id(run, base)
    before = _snapshot(run, base, image_id)
    if (
        read_state() != state
        or _local_image_id(run, base) != image_id
        or _snapshot(run, base, image_id) != before
        or read_state() != state
    ):
        raise ValueError("admitted base or live generation changed")
    return base


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("event")
    parser.add_argument("digest")
    args = parser.parse_args()
    try:
        print(select_base(args.event, args.digest))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        # Do not echo raw receipt fields, Docker output or input arguments.
        print("VERIFIER_BASE_SELECTION_REFUSED", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
