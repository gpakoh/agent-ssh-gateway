"""Activate an already qualified local verifier image on an unchanged release.

Run only in the serialized, exact-master manual release workflow, after
the normal deployment configuration preflights. No build, pull, registry
publication, LKG write, operator env edit, or SSHD replacement.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from scripts import ci_manual_release_guard, deploy_state

Pins = tuple[str, str]
ID = re.compile(r"sha256:[0-9a-f]{64}")
DIGEST = re.compile(r"[0-9a-f]{64}")
SHA = re.compile(r"[0-9a-f]{40}")
REF = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_./:-]*@sha256:[0-9a-f]{64}")
PIN_KEYS = ("MCP_VERIFIER_OVERLAY_IMAGE", "MCP_VERIFIER_OVERLAY_BASE")
SERVICES = ("web-ssh-gateway", "mcp-server", "ssh-gateway-sshd", "ssh-gateway-agent-sshd")
OAUTH = "mcp-oauth"
QUALIFIER = "/opt/mcp-wheelhouse-qualifier"


class ActivationError(RuntimeError):
    """Bounded, non-secret diagnostic; never include command output."""


class ActivationUncertain(ActivationError):
    """The Compose mutation timed out; its outcome is not established."""


def validate_compose_prefix(compose: str) -> list[str]:
    """Require the standard deployment Compose project, optionally pinned.

    deploy-from-registry.sh builds every overlay from BASE_COMPOSE, which
    pins ``--project-directory $ROOT/docker`` before ``-p``/``-f`` (issue
    #1297). Accept that optional prefix, then require the standard project
    and compose file exactly; anything else fails closed.
    """
    parts = shlex.split(compose)
    if parts[:2] != ["docker", "compose"]:
        raise ActivationError("activation requires standard deployment Compose project")
    rest = parts[2:]
    if rest[:1] == ["--project-directory"]:
        if len(rest) < 3 or not rest[1]:
            raise ActivationError("activation requires standard deployment Compose project")
        rest = rest[2:]
    if rest != ["-p", "web-ssh-gateway", "-f", "docker/docker-compose.yml"]:
        raise ActivationError("activation requires standard deployment Compose project")
    return parts


def activation_pins(image: str, digest: str, base: str) -> Pins:
    if (not DIGEST.fullmatch(digest) or not REF.fullmatch(base)
            or not base.endswith("@sha256:" + digest)
            or (image != "disabled" and not ID.fullmatch(image))):
        raise ActivationError("invalid or stale activation pins")
    return ("", "") if image == "disabled" else (image, base)


def activate_transaction(
    previous: Pins, desired: Pins, prepare: Callable[[], None],
    apply: Callable[[Pins], None], verify: Callable[[Pins], None],
    rollback_guard: Callable[[], None],
) -> None:
    prepare()
    if previous == desired:
        verify(desired)
        return
    try:
        apply(desired)
        verify(desired)
    except ActivationUncertain:
        # Docker may still be reconciling the timed-out request. Never race
        # it with another Compose mutation or claim that rollback succeeded.
        raise
    except (ActivationError, OSError, ValueError, KeyError, TypeError):
        try:
            rollback_guard()
            apply(previous)
            verify(previous)
        except (ActivationError, OSError, ValueError, KeyError, TypeError):
            raise ActivationError("activation failed; rollback unverified, manual investigation required") from None
        raise ActivationError("activation failed; previous pins restored and verified") from None


def _run(argv: list[str], *, env: Mapping[str, str] | None = None,
         timeout: int = 30, mutation: bool = False) -> str:
    try:
        result = subprocess.run(argv, env=env, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=timeout, check=True)
    except subprocess.TimeoutExpired:
        if mutation:
            raise ActivationUncertain("Compose outcome uncertain; inspect live state before recovery") from None
        raise ActivationError("bounded Docker or Compose operation timed out") from None
    except (OSError, subprocess.SubprocessError):
        raise ActivationError("bounded Docker or Compose operation failed") from None
    return result.stdout.strip()


def _inspect(kind: str, name: str) -> dict[str, Any]:
    value = json.loads(_run(["docker", kind, "inspect", name]))
    if not isinstance(value, list) or len(value) != 1 or not isinstance(value[0], dict):
        raise ActivationError("unexpected Docker inspection")
    return value[0]


def _env(container: dict[str, Any]) -> dict[str, str]:
    """Normalize Docker's explicit unset marker for the optional query DSN.

    Compose can preserve a bare passthrough key in Config.Env when the
    variable is unset. Do not equate that with an explicitly empty DSN:
    empty means the isolated query configuration must fail closed.
    Unknown bare keys or duplicate assignments remain ambiguous evidence.
    Never include environment values in diagnostics.
    """
    entries = container["Config"]["Env"]
    if not isinstance(entries, list):
        raise ActivationError("invalid Docker environment evidence")
    result: dict[str, str] = {}
    seen: set[str] = set()
    for item in entries:
        if not isinstance(item, str) or "\x00" in item:
            raise ActivationError("invalid Docker environment evidence")
        key, separator, value = item.partition("=")
        if not key or key in seen:
            raise ActivationError("invalid Docker environment evidence")
        seen.add(key)
        if not separator:
            if key != "MCP_POSTGRES_QUERY_DSN":
                raise ActivationError("invalid Docker environment evidence")
            continue
        result[key] = value
    return result


def _healthy(container: dict[str, Any]) -> bool:
    return (container["State"]["Status"] == "running"
            and container["State"].get("Health", {}).get("Status") == "healthy")


def _hash(container: dict[str, Any]) -> str:
    value = container["Config"]["Labels"]["com.docker.compose.config-hash"]
    if not isinstance(value, str) or not DIGEST.fullmatch(value):
        raise ActivationError("invalid live Compose hash")
    return value


def _lkg(path: str) -> dict[str, str]:
    fd = deploy_state._directory(path)
    try:
        state = deploy_state._read(fd)
    finally:
        os.close(fd)
    if state is None:
        raise ActivationError("last-known-good deployment required")
    return state


def _compose_hash(compose: list[str], env: Mapping[str, str]) -> str:
    rows = _run([*compose, "config", "--hash", OAUTH], env=env).splitlines()
    if len(rows) != 1:
        raise ActivationError("unexpected Compose service hash")
    parts = rows[0].split()
    if len(parts) != 2 or parts[0] != OAUTH or not DIGEST.fullmatch(parts[1]):
        raise ActivationError("invalid Compose service hash")
    return parts[1]


def _probe_overlay(image: str, base: str, base_id: str) -> None:
    if not ID.fullmatch(image):
        raise ActivationError("activation requires exact local image ID")
    candidate = _inspect("image", image)
    parent = _inspect("image", base_id)
    layers = parent["RootFS"]["Layers"]
    if (candidate["Id"] != image or not layers
            or candidate["RootFS"]["Layers"][:len(layers)] != layers
            or len(candidate["RootFS"]["Layers"]) <= len(layers)
            or candidate["Architecture"] != parent["Architecture"]
            or candidate["Os"] != parent["Os"]):
        raise ActivationError("qualified image does not extend exact live base")
    # No candidate source, no Docker socket, no networking and no writable
    # image filesystem. Only the image-owned admission helper is executed.
    code = ("import sys; sys.path.insert(0," + repr(QUALIFIER) + "); "
            "from examples.mcp_server.verifier_editable_image import verify_overlay_base; "
            "verify_overlay_base(sys.argv[1])")
    _run(["docker", "run", "--rm", "--pull", "never", "--network", "none",
          "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true",
          "--user", "mcpuser", "--memory", "256m", "--pids-limit", "64",
          "--entrypoint", "/usr/bin/python3", image, "-I", "-S", "-B", "-c", code, base],
         timeout=45)


def activate(args: argparse.Namespace) -> None:
    state = _lkg(args.state_dir)
    expected = args.expected_sha
    if not SHA.fullmatch(expected) or state["deploy_sha"] != expected:
        raise ActivationError("release differs from last-known-good state")
    refs = {SERVICES[0]: state["gateway_image"], SERVICES[1]: state["mcp_server_image"],
            SERVICES[2]: state["sshd_image"], SERVICES[3]: state["sshd_image"],
            OAUTH: state["mcp_server_image"]}
    repos = {SERVICES[0]: args.gateway_repo, SERVICES[1]: args.mcp_repo,
             SERVICES[2]: args.sshd_repo, SERVICES[3]: args.sshd_repo, OAUTH: args.mcp_repo}
    ids: dict[str, str] = {}
    for name, ref in refs.items():
        if not REF.fullmatch(ref) or not ref.startswith(repos[name] + "@sha256:"):
            raise ActivationError("untrusted LKG image reference")
        image = _inspect("image", ref)
        if not ID.fullmatch(image["Id"]) or ref not in image["RepoDigests"]:
            raise ActivationError("LKG image not available locally")
        ids[name] = image["Id"]
    base = refs[SERVICES[2]]
    desired = activation_pins(args.image, args.base_digest, base)
    compose = validate_compose_prefix(args.compose)

    def snapshot(*, oauth_health: bool = True) -> dict[str, dict[str, Any]]:
        containers = {name: _inspect("container", name) for name in refs}
        for name, container in containers.items():
            if container["Image"] != ids[name] or ((name != OAUTH or oauth_health) and not _healthy(container)):
                raise ActivationError("live deployment image or health drift")
            if name in (SERVICES[0], SERVICES[1], OAUTH) and _env(container).get("BUILD_SHA") != expected:
                raise ActivationError("live deployment release drift")
        return containers

    before = snapshot()
    live_env = _env(before[OAUTH])
    if live_env.get("MCP_VERIFIER_IMAGE") != base:
        raise ActivationError("live verifier base drift")
    previous: Pins = (live_env.get(PIN_KEYS[0], ""), live_env.get(PIN_KEYS[1], ""))
    if previous != ("", ""):
        if not ID.fullmatch(previous[0]) or not REF.fullmatch(previous[1]):
            raise ActivationError("previous overlay pins not restorable")
        if previous[1] == base and previous != desired:
            _probe_overlay(previous[0], base, ids[SERVICES[2]])
    if desired != ("", ""):
        _probe_overlay(desired[0], base, ids[SERVICES[2]])
    common = {**os.environ, "SSH_GATEWAY_SSHD_IMAGE": base,
              "MCP_SERVER_IMAGE": refs[OAUTH], "MCP_COMPOSE_RUNNER_IMAGE": refs[OAUTH],
              "WEB_SSH_GATEWAY_IMAGE": refs[SERVICES[0]]}

    def environment(pins: Pins) -> dict[str, str]:
        return {**common, **dict(zip(PIN_KEYS, pins, strict=True))}

    hashes = {pins: _compose_hash(compose, environment(pins)) for pins in (previous, desired)}
    if hashes[previous] != _hash(before[OAUTH]):
        raise ActivationError("live Compose configuration differs from reviewed baseline")

    def unchanged(*, oauth_health: bool = True) -> dict[str, dict[str, Any]]:
        if _lkg(args.state_dir) != state:
            raise ActivationError("deployment LKG changed")
        current = snapshot(oauth_health=oauth_health)
        if any(current[name]["Id"] != before[name]["Id"] for name in SERVICES):
            raise ActivationError("unrelated service generation changed")
        return current

    def prepare() -> None:
        ci_manual_release_guard.validate(
            Path.cwd(), {**os.environ, "MANUAL_RELEASE_EXPECTED_SHA": expected},
        )
        current = unchanged()
        if current[OAUTH]["Id"] != before[OAUTH]["Id"] or _hash(current[OAUTH]) != hashes[previous]:
            raise ActivationError("OAuth generation changed before activation")

    def apply(pins: Pins) -> None:
        _run([*compose, "up", "-d", "--no-deps", "--no-build", "--pull", "never", OAUTH],
             env=environment(pins), timeout=180, mutation=True)

    def verify(pins: Pins) -> None:
        deadline = time.monotonic() + 180
        while not _healthy(_inspect("container", OAUTH)):
            if time.monotonic() >= deadline:
                raise ActivationError("OAuth health did not recover")
            time.sleep(2)
        current = unchanged()
        oauth = current[OAUTH]
        env = _env(oauth)
        if (_hash(oauth) != hashes[pins] or env.get("MCP_VERIFIER_IMAGE") != base
                or tuple(env.get(k, "") for k in PIN_KEYS) != pins):
            raise ActivationError("effective OAuth configuration mismatch")
        _run(["docker", "exec", OAUTH, "docker", "version", "--format", "{{.Server.Version}}"])
        selector = (
            "import sys; sys.path.insert(0,'/app/examples/mcp_server'); "
            "from examples.mcp_server import candidate_verifier as v; "
            "assert v._selected_verifier_image(['pytest -q tests/test_build_info.py']) "
            "== ((sys.argv[1],sys.argv[2]) if sys.argv[1] and sys.argv[2]==sys.argv[3] "
            "else (sys.argv[3],'')); "
            "assert v._selected_verifier_image(['ruff check app']) == (sys.argv[3],'')"
        )
        _run(["docker", "exec", OAUTH, "python3", "-B", "-c", selector, *pins, base])
        _run(["docker", "exec", OAUTH, "python3", "scripts/mcp_oauth_black_box_smoke.py"], timeout=120)
        # Re-read identity after the authenticated SSH smoke.
        after = unchanged()
        if after[OAUTH]["Id"] != oauth["Id"] or _hash(after[OAUTH]) != hashes[pins]:
            raise ActivationError("OAuth generation changed during acceptance")

    def rollback_guard() -> None:
        current = unchanged(oauth_health=False)
        if _hash(current[OAUTH]) not in hashes.values():
            raise ActivationError("unrecognized OAuth generation; refuse blind rollback")

    activate_transaction(previous, desired, prepare, apply, verify, rollback_guard)
    print("VERIFIER_OVERLAY_ACTIVATION_PASS release=" + expected
          + " mode=" + ("enabled" if desired[0] else "disabled")
          + " other_services=unchanged images_rebuilt=0")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("state-dir", "expected-sha", "image", "base-digest",
                 "compose", "gateway-repo", "mcp-repo", "sshd-repo"):
        parser.add_argument("--" + name, required=True)
    try:
        activate(parser.parse_args())
    except ActivationError as exc:
        print("VERIFIER_OVERLAY_ACTIVATION_REFUSED: " + str(exc))
        return 1
    except (OSError, ValueError, KeyError, TypeError):
        print("VERIFIER_OVERLAY_ACTIVATION_REFUSED: invalid deployment evidence")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
