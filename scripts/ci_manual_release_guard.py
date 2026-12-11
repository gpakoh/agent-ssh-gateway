"""Admit an explicit manual CI rebuild/redeploy of the protected master tip.

The dispatcher supplies only the expected source SHA, not a command, image,
environment or host. Recheck the live master ref at the mutation boundary.
This is a freshness check, not an atomic lock on a remote Git ref; existing
workflow concurrency continues to serialize deployments.
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
from collections.abc import Mapping
from pathlib import Path

SHA = re.compile(r"[0-9a-f]{40}")
MASTER = "refs/heads/master"


def _git(root: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(root), *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except (OSError, subprocess.SubprocessError):
        raise ValueError("manual release Git evidence unavailable") from None
    return result.stdout.strip()


def validate(root: Path, env: Mapping[str, str], *, tracking_only: bool = False) -> str:
    expected = env.get("MANUAL_RELEASE_EXPECTED_SHA", "")
    if (
        env.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
        or env.get("GITHUB_REF") != MASTER
        or env.get("GITHUB_SERVER_URL") in (None, "", "https://github.com")
        or not SHA.fullmatch(expected)
        or env.get("GITHUB_SHA") != expected
    ):
        raise ValueError("manual release requires an exact Gitea master event SHA")
    if _git(root, "rev-parse", "HEAD") != expected:
        raise ValueError("manual release checkout differs from expected SHA")
    if tracking_only:
        # The scope job fetches exact event SHA and the remote-tracking refs
        # using a short-lived header, then clears that header before this step.
        observed = _git(root, "rev-parse", "refs/remotes/origin/master")
    else:
        # actions/checkout supplies repository-scoped read credentials in the
        # build/deploy jobs. Do not print Git stderr, URLs or auth headers.
        observed = _git(root, "ls-remote", "--exit-code", "origin", MASTER)
        observed = expected if observed == f"{expected}\t{MASTER}" else ""
    if observed != expected:
        raise ValueError("manual release master changed or could not be verified")
    return expected


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tracking-only", action="store_true")
    args = parser.parse_args()
    try:
        sha = validate(Path.cwd(), os.environ, tracking_only=args.tracking_only)
    except ValueError as exc:
        print(f"MANUAL_RELEASE_REFUSED: {exc}")
        return 2
    print(f"MANUAL_RELEASE_MASTER_VERIFIED={sha}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
