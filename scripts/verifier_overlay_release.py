"""Carry an already qualified verifier overlay through a normal release.

The live OAuth configuration is observed before container replacement and
bound to the trusted LKG and exact local executor image. This is not a
qualification or activation mechanism for a new base.
"""
from __future__ import annotations

import argparse
import os
import sys

from scripts import activate_verifier_overlay as overlay
from scripts import deploy_state

DISABLED: overlay.Pins = ("", "")


def _state(directory: str) -> dict[str, str] | None:
    fd = deploy_state._directory(directory)
    try:
        return deploy_state._read(fd)
    finally:
        os.close(fd)


def _local_image(ref: str, repo: str) -> str:
    if not overlay.REF.fullmatch(ref) or not ref.startswith(repo + "@sha256:"):
        raise overlay.ActivationError("untrusted LKG image reference")
    image = overlay._inspect("image", ref)
    if not overlay.ID.fullmatch(image["Id"]) or ref not in image["RepoDigests"]:
        raise overlay.ActivationError("LKG image unavailable locally")
    return image["Id"]


def _live_pins(state: dict[str, str], mcp_repo: str, sshd_repo: str) -> overlay.Pins:
    live = overlay._inspect("container", overlay.OAUTH)
    env = overlay._env(live)
    pins: overlay.Pins = (
        env.get(overlay.PIN_KEYS[0], ""), env.get(overlay.PIN_KEYS[1], ""),
    )
    if pins == DISABLED:
        return pins
    base = state["sshd_image"]
    if not overlay.ID.fullmatch(pins[0]) or pins[1] != base:
        raise overlay.ActivationError("live overlay pins invalid or stale")
    mcp_id = _local_image(state["mcp_server_image"], mcp_repo)
    base_id = _local_image(base, sshd_repo)
    if (not overlay.SHA.fullmatch(state["deploy_sha"])
            or live["Image"] != mcp_id
            or env.get("BUILD_SHA") != state["deploy_sha"]
            or env.get("MCP_VERIFIER_IMAGE") != base):
        raise overlay.ActivationError("live overlay not bound to LKG release")
    for name in overlay.SERVICES[2:]:
        if overlay._inspect("container", name)["Image"] != base_id:
            raise overlay.ActivationError("live executor base drift")
    overlay._probe_overlay(pins[0], base, base_id)
    # Do not accept a replacement or altered pin pair during qualification.
    after = overlay._inspect("container", overlay.OAUTH)
    if after["Id"] != live["Id"] or overlay._env(after) != env:
        raise overlay.ActivationError("OAuth generation changed while observing pins")
    for name in overlay.SERVICES[2:]:
        if overlay._inspect("container", name)["Image"] != base_id:
            raise overlay.ActivationError("live executor base changed")
    return pins


def release_plan(directory: str, new_base: str, mcp_repo: str, sshd_repo: str) -> tuple[overlay.Pins, overlay.Pins]:
    """Return rollback and next-release pins; never activate an ambient value."""
    if not overlay.REF.fullmatch(new_base) or not new_base.startswith(sshd_repo + "@sha256:"):
        raise overlay.ActivationError("new executor reference must be exact")
    state = _state(directory)
    previous = DISABLED if state is None else _live_pins(state, mcp_repo, sshd_repo)
    if _state(directory) != state:
        raise overlay.ActivationError("LKG changed while observing overlay")
    configured = tuple(os.environ.get(key, "") for key in overlay.PIN_KEYS)
    if configured != DISABLED and configured != previous:
        raise overlay.ActivationError("ambient overlay pins differ; use qualified activation")
    return previous, previous if previous[1] == new_base else DISABLED


def verify_release(base: str, pins: overlay.Pins) -> None:
    """Check actual post-deploy pin pair before accepting the release."""
    if pins != DISABLED and (not overlay.ID.fullmatch(pins[0]) or pins[1] != base):
        raise overlay.ActivationError("invalid expected release pins")
    live = overlay._inspect("container", overlay.OAUTH)
    env = overlay._env(live)
    if (env.get("MCP_VERIFIER_IMAGE") != base
            or tuple(env.get(k, "") for k in overlay.PIN_KEYS) != pins):
        raise overlay.ActivationError("effective release overlay pins differ")
    # The release must prove its exact executor even when no overlay is
    # enabled. The ordinary rollback can still use its explicitly validated
    # legacy local image ID; an enabled overlay always needs a registry digest.
    if not overlay.REF.fullmatch(base) and not (pins == DISABLED and overlay.ID.fullmatch(base)):
        raise overlay.ActivationError("invalid expected executor reference")
    parent = overlay._inspect("image", base)
    if (not overlay.ID.fullmatch(parent["Id"])
            or (base != parent["Id"] and base not in parent["RepoDigests"])):
        raise overlay.ActivationError("release executor image unavailable")
    for name in overlay.SERVICES[2:]:
        executor = overlay._inspect("container", name)
        if executor["Image"] != parent["Id"] or executor["Config"]["Image"] != base:
            raise overlay.ActivationError("release executor base drift")
    if pins != DISABLED:
        image = overlay._inspect("image", pins[0])
        if image["Id"] != pins[0]:
            raise overlay.ActivationError("release overlay image unavailable")
        # Confirm that the newly deployed verifier actually selects the pins,
        # not just that Compose recorded the expected environment.
        selector = (
            "import sys; sys.path.insert(0,'/app/examples/mcp_server'); "
            "from examples.mcp_server import candidate_verifier as v; "
            "assert v._selected_verifier_image(['pytest -q tests/test_build_info.py']) "
            "== (sys.argv[1],sys.argv[2]); "
            "assert v._selected_verifier_image(['ruff check app']) == (sys.argv[2],'')"
        )
        overlay._run(["docker", "exec", overlay.OAUTH, "python3", "-B", "-c", selector, *pins])
        after = overlay._inspect("container", overlay.OAUTH)
        if after["Id"] != live["Id"] or overlay._env(after) != env:
            raise overlay.ActivationError("OAuth generation changed during acceptance")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    plan = sub.add_parser("plan")
    for name in ("state-dir", "new-base", "mcp-repo", "sshd-repo"):
        plan.add_argument("--" + name, required=True)
    verify = sub.add_parser("verify")
    for name in ("base", "image", "overlay-base"):
        verify.add_argument("--" + name, required=True)
    args = parser.parse_args()
    try:
        if args.action == "plan":
            previous, desired = release_plan(args.state_dir, args.new_base, args.mcp_repo, args.sshd_repo)
            # Fixed four validated fields, no shell evaluation or secret output.
            print(" ".join(value or "-" for value in (*previous, *desired)))
        else:
            verify_release(args.base, (args.image, args.overlay_base))
    except overlay.ActivationError as exc:
        print("VERIFIER_OVERLAY_RELEASE_REFUSED: " + str(exc), file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError):
        print("VERIFIER_OVERLAY_RELEASE_REFUSED: invalid deployment evidence", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
