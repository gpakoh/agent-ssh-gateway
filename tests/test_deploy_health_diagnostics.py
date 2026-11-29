"""Exercise failure diagnostics without Docker, credentials or real containers."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "deploy-from-registry.sh"


def _diagnose(
    snapshot: str,
    inspect_rc: int,
    http: str,
    http_rc: int,
    container: str = "web-ssh-gateway",
) -> subprocess.CompletedProcess[str]:
    source = SCRIPT.read_text(encoding="utf-8")
    function = "dump_health_failure_diagnostics() {" + source.split(
        "dump_health_failure_diagnostics() {", 1
    )[1].split("\n# Docker's 30s", 1)[0]
    harness = r"""
set -euo pipefail
SNAPSHOT="$1" INSPECT_RC="$2" HTTP="$3" HTTP_RC="$4" CONTAINER="$5"
timeout() {
  [[ "$1" == -k && "$2" == 2 && "$3" == 8 ]] || return 99
  shift 3
  "$@"
}
docker() {
  case "$1" in
    inspect)
      [[ "$2" == --format && "$4" == "$CONTAINER" && "$#" == 4 ]] || return 99
      [[ "$3" == *'.State.OOMKilled'* && "$3" == *'.State.Health.Log'* &&
         "$3" == *'.ExitCode'* && "$3" != *'.Output'* && "$3" != *'.Config'* &&
         "$3" != *'.State.Error'* ]] || return 99
      printf '%s\n' "$SNAPSHOT"
      return "$INSPECT_RC" ;;
    exec)
      [[ "$2" == "$CONTAINER" ]] || return 99
      printf '%s\n' "$HTTP"
      return "$HTTP_RC" ;;
    *) return 99 ;;
  esac
}
"""
    return subprocess.run(
        [
            "bash", "-c",
            harness + "\n" + function + '\ndump_health_failure_diagnostics "$CONTAINER" "$CONTAINER"',
            "test", snapshot, str(inspect_rc), http, str(http_rc), container,
        ],
        text=True,
        capture_output=True,
        timeout=5,
        check=False,
    )


@pytest.mark.parametrize(
    "snapshot",
    [
        "running|false|0|0|unhealthy|3|1,1,1,",
        "exited|true|137|2|none|0|",
        "restarting|false|1|4|starting|0|",
    ],
)
def test_lifecycle_survives_unavailable_http(snapshot: str) -> None:
    result = _diagnose(snapshot, 0, "", 1)
    assert result.returncode == 0
    assert f"probe exits): {snapshot}" in result.stdout
    assert "health detail: unavailable" in result.stdout


@pytest.mark.parametrize(
    ("snapshot", "rc"),
    [
        ("raw-secret", 0),
        ("running|false|0|0|unhealthy|1|1,\nraw-secret", 0),
        ("running|false|0|0|unhealthy|1|1,", 124),
        ("running|false|0|0|unhealthy|1|1,2,3,4,5,6,", 0),
    ],
)
def test_invalid_or_incomplete_inspect_output_is_not_logged(snapshot: str, rc: int) -> None:
    result = _diagnose(snapshot, rc, '{"status":"ok","ready":true}', 0)
    assert result.returncode == 0
    assert "lifecycle: unavailable" in result.stdout
    assert snapshot not in result.stdout
    assert 'health detail: {"status":"ok","ready":true}' in result.stdout


def test_failed_http_command_does_not_publish_partial_output() -> None:
    result = _diagnose("running|false|0|0|unhealthy|1|1,", 0, "partial-secret", 124)
    assert result.returncode == 0
    assert "health detail: unavailable" in result.stdout
    assert "partial-secret" not in result.stdout


def test_other_services_do_not_expose_diagnostics() -> None:
    result = _diagnose("raw-secret", 0, "partial-secret", 0, "mcp-oauth")
    assert result.returncode == 0
    assert result.stdout == ""
