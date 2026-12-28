"""Host-smoke: live PostgreSQL / persistent-session / command-plane readiness.

Issue #1297: host-smoke passed with the database down because nothing
checked mcp-postgres or the gateway's /health readiness fields. This test
asserts, against the live stack on the host-smoke runner:

- the ``mcp-postgres`` and ``ssh-gateway-redis`` containers report Docker
  health ``healthy``;
- the gateway's ``/health`` JSON reports ``redis=true``, ``postgres=true``,
  ``persistent_sessions=true``, ``ready=true`` and
  ``command_plane.state == "ready"`` (not merely ``status == "ok"``).

Skipped only when the docker CLI itself is unavailable on this runner.
When docker is present, a missing/unreachable container or an unavailable
``/health`` is a failure, not a skip: pytest reports skips with exit 0, so
a skip here would let a DB-down stack pass the CI gate green. The CI
host-smoke job additionally requires exactly ``3 passed`` and no
``skipped`` for this file.

Usage:
  python -m pytest tests/test_postgres_readiness_host_smoke.py -v
"""

import json
import os
import shutil
import subprocess
import urllib.error
import urllib.request

import pytest

pytestmark = pytest.mark.host_smoke

POSTGRES_CONTAINER = os.environ.get("POSTGRES_SMOKE_CONTAINER", "mcp-postgres")
REDIS_CONTAINER = os.environ.get("REDIS_SMOKE_CONTAINER", "ssh-gateway-redis")
GATEWAY_CONTAINER = os.environ.get("GATEWAY_SMOKE_CONTAINER", "web-ssh-gateway")
GATEWAY_HEALTH_URL = os.environ.get(
    "GATEWAY_HEALTH_URL", "http://127.0.0.1:8085/health"
)


def _docker_available() -> bool:
    return shutil.which("docker") is not None


def _require_docker() -> None:
    if not _docker_available():
        pytest.skip("docker CLI not available on this runner")


def _docker_inspect_health(container: str) -> str | None:
    """Return the container's Docker health status, or None if absent."""
    result = subprocess.run(
        [
            "docker",
            "inspect",
            "--format",
            "{{.State.Health.Status}}",
            container,
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _require_healthy(container: str) -> None:
    """Fail (never skip) when docker is present but the container is not healthy."""
    _require_docker()
    status = _docker_inspect_health(container)
    assert status is not None, (
        f"container {container} not running or unreachable on this host"
    )
    assert status == "healthy", (
        f"{container} Docker health is {status!r}, expected 'healthy'"
    )


def _fetch_gateway_health() -> dict:
    with urllib.request.urlopen(GATEWAY_HEALTH_URL, timeout=10) as response:
        return json.load(response)


def test_mcp_postgres_is_healthy():
    _require_healthy(POSTGRES_CONTAINER)


def test_redis_is_healthy():
    _require_healthy(REDIS_CONTAINER)


def test_gateway_health_reports_redis_postgres_persistent_sessions_and_command_plane():
    _require_docker()
    status = _docker_inspect_health(GATEWAY_CONTAINER)
    assert status is not None, (
        f"container {GATEWAY_CONTAINER} not running or unreachable on this host"
    )
    try:
        health = _fetch_gateway_health()
    except (OSError, ValueError, urllib.error.URLError) as exc:
        pytest.fail(f"gateway /health unavailable on this host: {exc}")
    assert health.get("redis") is True, (
        f"gateway /health redis={health.get('redis')!r}, expected True"
    )
    assert health.get("postgres") is True, (
        f"gateway /health postgres={health.get('postgres')!r}, expected True"
    )
    assert health.get("persistent_sessions") is True, (
        "gateway /health persistent_sessions="
        f"{health.get('persistent_sessions')!r}, expected True"
    )
    assert health.get("ready") is True, (
        f"gateway /health ready={health.get('ready')!r}, expected True"
    )
    command_plane = health.get("command_plane") or {}
    assert command_plane.get("state") == "ready", (
        f"gateway /health command_plane.state="
        f"{command_plane.get('state')!r}, expected 'ready'"
    )
