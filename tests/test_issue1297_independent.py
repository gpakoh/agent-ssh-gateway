"""Independent regression tests for issue #1297 / PR #1303.

Written by an independent tester, not by the PR author. The defect: the
compose project directory resolved to a stale worktree where
``docker/mcp-postgres/init.sql`` was a *directory* (auto-created by Docker
from the short-syntax bind), so ``mcp-postgres`` exited 127 and the deploy
smoke still passed with the DB down.

These tests exercise the *behaviour* of the fix, not only its text:

- ``scripts/deploy.sh`` is executed for real against a stub ``docker`` and
  ``git`` on PATH in a throwaway copy of the checkout, so "no compose up
  attempted" is proven by the stub's call log, not by string matching.
- The preflight block of ``scripts/deploy-from-registry.sh`` is extracted
  verbatim (from the ``if ! test -f`` guard to the end of the ``case``)
  and executed against a fixture tree, so the registry path is covered
  without running the whole deploy.
- The compose bind is parsed as YAML and asserted structurally.
- The smoke gate is checked statically (no health-assertion helper exists
  in Python, so the inline ``python3 -c`` predicate is the unit under
  test: it is extracted and executed against canned ``/health`` payloads).
- The host-smoke test is checked for field-level assertions, and the
  predicate itself is exercised against degraded payloads.

Sensitivity (TEST-09): the behavioural preflight tests and the compose /
smoke static tests fail on base master ``e8e8ad00`` and pass here.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
DEPLOY_SH = ROOT / "scripts" / "deploy.sh"
DEPLOY_REGISTRY_SH = ROOT / "scripts" / "deploy-from-registry.sh"
COMPOSE_PATH = ROOT / "docker" / "docker-compose.yml"
HOST_SMOKE_PATH = ROOT / "tests" / "test_postgres_readiness_host_smoke.py"
INIT_REL = Path("docker") / "mcp-postgres" / "init.sql"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _copy_tree(src: Path, dst: Path) -> None:
    """Copy only what deploy.sh needs: scripts + docker/mcp-postgres + projects.yaml."""
    (dst / "scripts").mkdir(parents=True)
    shutil.copy2(src / "scripts" / "deploy.sh", dst / "scripts" / "deploy.sh")
    (dst / INIT_REL.parent).mkdir(parents=True)
    shutil.copy2(src / INIT_REL, dst / INIT_REL)
    shutil.copy2(src / "projects.yaml", dst / "projects.yaml")


def _write_stub_bin(bin_dir: Path, log: Path) -> None:
    """Stub ``docker`` (records every invocation, exits 0) and ``git``."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    docker = bin_dir / "docker"
    docker.write_text(
        "#!/usr/bin/env bash\n"
        f'echo "docker $*" >> {log}\n'
        "exit 0\n",
        encoding="utf-8",
    )
    docker.chmod(0o755)
    git = bin_dir / "git"
    git.write_text(
        "#!/usr/bin/env bash\n"
        'if [ "$1" = "rev-parse" ]; then echo "deadbeef"; fi\n'
        "exit 0\n",
        encoding="utf-8",
    )
    git.chmod(0o755)


def _run_deploy_sh(work: Path) -> subprocess.CompletedProcess:
    log = work / "docker_calls.log"
    bin_dir = work / "bin"
    _write_stub_bin(bin_dir, log)
    env_path = str(bin_dir) + ":" + "/usr/bin:/bin"
    result = subprocess.run(
        ["bash", str(work / "scripts" / "deploy.sh")],
        capture_output=True,
        text=True,
        timeout=60,
        env={"PATH": env_path, "HOME": str(work)},
    )
    return result


def _docker_calls(work: Path) -> list[str]:
    log = work / "docker_calls.log"
    if not log.exists():
        return []
    return [line for line in log.read_text(encoding="utf-8").splitlines() if line]


def _extract_registry_preflight(text: str) -> str:
    """Extract the check_bind_file preflight block verbatim from the registry script."""
    start = text.index("check_bind_file() {")
    end = text.index('check_bind_file "$ROOT/docker/mcp-postgres/init.sql"', start)
    # Include the init.sql call and the projects.yaml guard that follows it.
    end = text.index("\nfi", end) + len("\nfi")
    return text[start:end]


def _run_registry_preflight(root: Path) -> subprocess.CompletedProcess:
    block = _extract_registry_preflight(DEPLOY_REGISTRY_SH.read_text(encoding="utf-8"))
    script = (
        f'ROOT="$(realpath "{root}")"\nset -euo pipefail\n'
        f'PROJECTS_YAML_PATH=""\n{block}\necho PREFLIGHT_OK\n'
    )
    return subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        timeout=30,
        env={"PATH": "/usr/bin:/bin", "HOME": str(root)},
    )


def _extract_smoke(text: str) -> str:
    return text.split("smoke() {", 1)[1].split("\n}\n", 1)[0]


def _extract_health_predicate(smoke: str) -> str:
    """Return the python3 -c predicate from the smoke readiness check."""
    match = re.search(
        r'docker exec web-ssh-gateway python3 -c \\\s*\n\s*"([^"]*)"',
        smoke,
    )
    assert match, "smoke must contain a `docker exec web-ssh-gateway python3 -c` readiness check"
    return match.group(1)


def _eval_health_predicate(predicate: str, payload: dict) -> int:
    """Run the extracted predicate with urllib stubbed to return ``payload``.

    Returns the predicate's exit code (0 = ready, 1 = not ready).
    """
    harness = (
        "import json, sys, types, urllib.request\n"
        "payload = json.loads(sys.argv[1])\n"
        "class _Resp:\n"
        "    def __enter__(self): return self\n"
        "    def __exit__(self, *a): return False\n"
        "    def read(self): return json.dumps(payload).encode()\n"
        "urllib.request.urlopen = lambda *a, **k: _Resp()\n"
        + predicate
        + "\n"
    )
    result = subprocess.run(
        ["python3", "-c", harness, json.dumps(payload)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode in (0, 1), f"predicate errored: {result.stderr}"
    return result.returncode


# ---------------------------------------------------------------------------
# 1-3. Behavioural preflight: scripts/deploy.sh (real execution, stub docker)
# ---------------------------------------------------------------------------


class TestDeployShPreflightBehaviour:
    def test_init_sql_as_directory_fails_closed_and_never_calls_compose(self, tmp_path):
        work = tmp_path / "checkout"
        _copy_tree(ROOT, work)
        init = work / INIT_REL
        init.unlink()
        init.mkdir()  # the original defect: directory in place of the file
        result = _run_deploy_sh(work)
        assert result.returncode != 0, result.stdout + result.stderr
        assert "init.sql" in (result.stderr + result.stdout)
        assert _docker_calls(work) == [], (
            f"compose/docker must not be attempted when init.sql is a directory: "
            f"{_docker_calls(work)}"
        )

    def test_init_sql_missing_fails_closed_and_never_calls_compose(self, tmp_path):
        work = tmp_path / "checkout"
        _copy_tree(ROOT, work)
        (work / INIT_REL).unlink()
        result = _run_deploy_sh(work)
        assert result.returncode != 0, result.stdout + result.stderr
        assert _docker_calls(work) == [], (
            f"compose/docker must not be attempted when init.sql is missing: "
            f"{_docker_calls(work)}"
        )

    def test_init_sql_regular_file_passes_preflight_and_invokes_compose(self, tmp_path):
        work = tmp_path / "checkout"
        _copy_tree(ROOT, work)
        result = _run_deploy_sh(work)
        assert result.returncode == 0, result.stdout + result.stderr
        calls = _docker_calls(work)
        assert calls, "expected a docker compose invocation"
        assert any(
            "compose" in c and "--project-directory" in c and "up" in c for c in calls
        ), calls
        assert any("--project-directory" in c for c in calls), calls

    def test_external_compose_project_directory_is_ignored(self, tmp_path):
        """A stale external COMPOSE_PROJECT_DIRECTORY must not redirect binds."""
        work = tmp_path / "checkout"
        _copy_tree(ROOT, work)
        stale = tmp_path / "stale-worktree"
        (stale / INIT_REL.parent).mkdir(parents=True)
        (stale / INIT_REL).mkdir()  # stale tree has init.sql as a directory
        bin_dir = work / "bin"
        log = work / "docker_calls.log"
        _write_stub_bin(bin_dir, log)
        env = {
            "PATH": str(bin_dir) + ":/usr/bin:/bin",
            "HOME": str(work),
            "COMPOSE_PROJECT_DIRECTORY": str(stale),
        }
        result = subprocess.run(
            ["bash", str(work / "scripts" / "deploy.sh")],
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        calls = _docker_calls(work)
        assert calls, "expected a docker compose invocation"
        assert any(str(work / "docker") in c for c in calls), (
            f"project directory must be pinned to this checkout: {calls}"
        )


class TestRegistryPreflightBehaviour:
    """The preflight block extracted verbatim from deploy-from-registry.sh."""

    def test_init_sql_as_directory_fails_closed(self, tmp_path):
        root = tmp_path / "checkout"
        (root / INIT_REL.parent).mkdir(parents=True)
        (root / INIT_REL).mkdir()
        result = _run_registry_preflight(root)
        assert result.returncode != 0, result.stdout + result.stderr
        assert "PREFLIGHT_OK" not in result.stdout

    def test_init_sql_missing_fails_closed(self, tmp_path):
        root = tmp_path / "checkout"
        (root / INIT_REL.parent).mkdir(parents=True)
        result = _run_registry_preflight(root)
        assert result.returncode != 0, result.stdout + result.stderr
        assert "PREFLIGHT_OK" not in result.stdout

    def test_init_sql_regular_file_passes(self, tmp_path):
        root = tmp_path / "checkout"
        (root / INIT_REL.parent).mkdir(parents=True)
        (root / INIT_REL).write_text("SELECT 1;\n", encoding="utf-8")
        (root / "projects.yaml").write_text("projects: {}\n", encoding="utf-8")
        result = _run_registry_preflight(root)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "PREFLIGHT_OK" in result.stdout

    def test_symlink_escaping_root_docker_fails_closed(self, tmp_path):
        root = tmp_path / "checkout"
        (root / INIT_REL.parent).mkdir(parents=True)
        (root / "projects.yaml").write_text("projects: {}\n", encoding="utf-8")
        outside = tmp_path / "elsewhere.sql"
        outside.write_text("SELECT 1;\n", encoding="utf-8")
        (root / INIT_REL).symlink_to(outside)
        result = _run_registry_preflight(root)
        assert result.returncode != 0, result.stdout + result.stderr
        assert "outside" in (result.stderr + result.stdout)

    def test_symlinked_ancestor_does_not_false_positive(self, tmp_path):
        """Physical ROOT (realpath) must match the physical resolved bind."""
        real = tmp_path / "real-checkout"
        (real / INIT_REL.parent).mkdir(parents=True)
        (real / INIT_REL).write_text("SELECT 1;\n", encoding="utf-8")
        (real / "projects.yaml").write_text("projects: {}\n", encoding="utf-8")
        link = tmp_path / "linked-checkout"
        link.symlink_to(real, target_is_directory=True)
        result = _run_registry_preflight(link)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "PREFLIGHT_OK" in result.stdout


# ---------------------------------------------------------------------------
# 4. Compose bind: long syntax, create_host_path: false (parsed YAML)
# ---------------------------------------------------------------------------


class TestComposeInitBind:
    @pytest.fixture
    def postgres(self):
        compose = yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))
        return compose["services"]["mcp-postgres"]

    def test_init_sql_bind_is_long_syntax_with_create_host_path_false(self, postgres):
        dict_mounts = [m for m in postgres["volumes"] if isinstance(m, dict)]
        assert dict_mounts, f"no long-syntax mounts in {postgres['volumes']}"
        init_mounts = [
            m for m in dict_mounts if m.get("target") == "/docker-entrypoint-initdb.d/init.sql"
        ]
        assert len(init_mounts) == 1, postgres["volumes"]
        mount = init_mounts[0]
        assert mount["type"] == "bind"
        assert mount["source"] == "./mcp-postgres/init.sql"
        assert mount["read_only"] is True
        assert mount["bind"]["create_host_path"] is False

    def test_no_short_syntax_init_sql_bind_remains(self, postgres):
        short = [m for m in postgres["volumes"] if isinstance(m, str)]
        assert not any("mcp-postgres/init.sql" in m for m in short), postgres["volumes"]

    def test_init_sql_is_a_regular_file_in_checkout(self):
        assert ROOT.joinpath(*INIT_REL.parts).is_file()


# ---------------------------------------------------------------------------
# 5. Deploy smoke: mcp-postgres health before gateway + readiness fields
# ---------------------------------------------------------------------------


class TestDeploySmokeGating:
    @pytest.fixture
    def smoke(self):
        return _extract_smoke(DEPLOY_REGISTRY_SH.read_text(encoding="utf-8"))

    def test_smoke_waits_for_mcp_postgres_before_gateway(self, smoke):
        assert 'wait_docker_health "mcp-postgres" mcp-postgres 120' in smoke
        assert 'wait_docker_health "web-ssh-gateway" web-ssh-gateway 120' in smoke
        assert smoke.index('wait_docker_health "mcp-postgres"') < smoke.index(
            'wait_docker_health "web-ssh-gateway"'
        )

    def test_smoke_readiness_check_is_gated_on_prior_health(self, smoke):
        """The /health assertion must only run when all prior waits passed."""
        health_idx = smoke.index("/health readiness")
        assert "if $ok; then" in smoke[:health_idx], (
            "readiness assertion must be inside an `if $ok` gate"
        )

    def test_health_predicate_accepts_fully_ready_payload(self, smoke):
        predicate = _extract_health_predicate(smoke)
        payload = {
            "status": "ok",
            "redis": True,
            "postgres": True,
            "persistent_sessions": True,
            "ready": True,
            "command_plane": {"state": "ready"},
        }
        assert _eval_health_predicate(predicate, payload) == 0

    @pytest.mark.parametrize(
        "mutated",
        [
            {"status": "ok", "redis": False, "postgres": True, "persistent_sessions": True, "ready": True, "command_plane": {"state": "ready"}},
            {"status": "ok", "redis": True, "postgres": False, "persistent_sessions": True, "ready": True, "command_plane": {"state": "ready"}},
            {"status": "ok", "redis": True, "postgres": True, "persistent_sessions": False, "ready": True, "command_plane": {"state": "ready"}},
            {"status": "ok", "redis": True, "postgres": True, "persistent_sessions": True, "ready": False, "command_plane": {"state": "ready"}},
            {"status": "ok", "redis": True, "postgres": True, "persistent_sessions": True, "ready": True, "command_plane": {"state": "degraded"}},
            {"status": "degraded", "redis": True, "postgres": True, "persistent_sessions": True, "ready": True, "command_plane": {"state": "ready"}},
            # DB down: the original false-pass shape (status ok, ready false).
            {"status": "ok", "redis": False, "postgres": False, "persistent_sessions": False, "ready": False, "command_plane": {"state": "unavailable"}},
            # Missing command_plane entirely.
            {"status": "ok", "redis": True, "postgres": True, "persistent_sessions": True, "ready": True},
        ],
    )
    def test_health_predicate_rejects_degraded_payloads(self, smoke, mutated):
        predicate = _extract_health_predicate(smoke)
        assert _eval_health_predicate(predicate, mutated) == 1, mutated

    def test_no_python_health_assertion_helper_exists(self):
        """Document the seam: the readiness predicate lives only in the shell script.

        No Python file under scripts/ implements the full
        postgres/persistent_sessions/ready/command_plane predicate. If a
        helper appears later, this test forces the independent suite to be
        re-pointed at it instead of silently passing on text.
        """
        hits = []
        for path in (ROOT / "scripts").glob("*.py"):
            text = path.read_text(encoding="utf-8", errors="ignore")
            if (
                "persistent_sessions" in text
                and "command_plane" in text
                and "ready" in text
            ):
                hits.append(str(path))
        assert hits == [], f"unexpected helper found: {hits}"


# ---------------------------------------------------------------------------
# 6. Host-smoke asserts readiness fields, not just HTTP 200
# ---------------------------------------------------------------------------


class TestHostSmokeReadinessAssertions:
    def test_host_smoke_asserts_all_readiness_fields(self):
        text = HOST_SMOKE_PATH.read_text(encoding="utf-8")
        assert "pytest.mark.host_smoke" in text
        assert 'health.get("postgres") is True' in text
        assert 'health.get("persistent_sessions") is True' in text
        assert 'health.get("ready") is True' in text
        assert 'command_plane.get("state") == "ready"' in text
        # Skip is reserved for a missing docker CLI only; a missing or
        # unhealthy container with docker present must fail, not skip.
        assert 'pytest.skip("docker CLI not available on this runner")' in text
        assert text.count("pytest.skip") == 1
        assert "pytest.fail" in text

    def test_host_smoke_does_not_accept_status_ok_alone(self):
        """The readiness test must not be satisfiable by status == 'ok'."""
        text = HOST_SMOKE_PATH.read_text(encoding="utf-8")
        readiness_test = text.split(
            "def test_gateway_health_reports_redis_postgres_persistent_sessions_and_command_plane", 1
        )[1]
        assert 'health.get("status")' not in readiness_test, (
            "readiness test must assert the field-level contract, not status"
        )
        assert 'health.get("postgres") is True' in readiness_test

    def test_host_smoke_checks_postgres_docker_health(self):
        text = HOST_SMOKE_PATH.read_text(encoding="utf-8")
        assert "def test_mcp_postgres_is_healthy" in text
        assert 'status == "healthy"' in text
        assert "mcp-postgres" in text
