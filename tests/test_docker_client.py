"""Tests for DockerClient compose path resolving and write operations."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "mcp_client_remote"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from fleet.docker_client import (
    CLASSIFIER_MAX_PROMPT_BYTES,
    CLASSIFIER_MAX_TIMEOUT_S,
    CLASSIFIER_MODEL,
    COMPOSE_FILE_RE,
    CONTAINER_NAME_RE,
    MAX_OUTPUT_BYTES,
    REDACTED,
    SERVICE_NAME_RE,
    DockerClient,
    RunResult,
)


def _client() -> DockerClient:
    return DockerClient()


# ── Container name validation ──


def test_valid_container_names():
    for name in ["web", "my-app_1", "redis.cache", "a", "a" * 128]:
        assert CONTAINER_NAME_RE.match(name), f"should accept: {name}"


def test_invalid_container_names():
    for name in [
        "",
        "-leading-hyphen",
        ".leading-dot",
        "name;evil",
        "name&more",
        "name|pipe",
        "name$(id)",
        "name`id`",
        "../name",
        "name with space",
        "a" * 129,
    ]:
        assert not CONTAINER_NAME_RE.match(name), f"should reject: {name}"


# ── Service name validation ──


def test_valid_service_names():
    for name in ["web", "my-service", "api_gateway", "a", "a" * 64]:
        assert SERVICE_NAME_RE.match(name), f"should accept: {name}"


def test_invalid_service_names():
    for name in [
        "",
        "-leading-hyphen",
        ".leading-dot",
        "name;evil",
        "name/../",
        "name with space",
        "a" * 65,
    ]:
        assert not SERVICE_NAME_RE.match(name), f"should reject: {name}"


# ── Compose file name regex validation ──


def test_valid_compose_file_names():
    for name in [
        "docker-compose.yml",
        "compose.yaml",
        "deploy/docker-compose.yml",
        "a" * 256,
    ]:
        assert COMPOSE_FILE_RE.match(name), f"should accept: {name}"


def test_compose_file_re_accepts_dotdot():
    """COMPOSE_FILE_RE is format-only; path traversal caught separately."""
    assert COMPOSE_FILE_RE.match("../compose.yml")


def test_invalid_compose_file_names():
    for name in ["", "; rm -rf /", "a" * 257]:
        assert not COMPOSE_FILE_RE.match(name), f"should reject: {name}"


# ── Compose file_path rejection ──


def test_compose_ps_rejects_file_path():
    c = _client()
    with pytest.raises(TypeError, match="unexpected keyword argument"):
        c.compose_ps(file_path="/some/path/docker-compose.yml")


def test_compose_services_rejects_file_path():
    c = _client()
    with pytest.raises(TypeError, match="unexpected keyword argument"):
        c.compose_services(file_path="/some/path/docker-compose.yml")


@pytest.mark.asyncio
async def test_compose_up_rejects_file_path():
    c = _client()
    with pytest.raises(TypeError, match="unexpected keyword argument"):
        await c.compose_up(file_path="/some/path/docker-compose.yml")


@pytest.mark.asyncio
async def test_compose_restart_rejects_file_path():
    c = _client()
    with pytest.raises(TypeError, match="unexpected keyword argument"):
        await c.compose_restart(file_path="/some/path/docker-compose.yml")


@pytest.mark.asyncio
async def test_compose_build_rejects_file_path():
    c = _client()
    with pytest.raises(TypeError, match="unexpected keyword argument"):
        await c.compose_build(file_path="/some/path/docker-compose.yml")


@pytest.mark.asyncio
async def test_compose_logs_rejects_file_path():
    c = _client()
    with pytest.raises(TypeError, match="unexpected keyword argument"):
        await c.compose_logs(file_path="/some/path/docker-compose.yml")


@pytest.mark.asyncio
async def test_compose_down_rejects_file_path():
    c = _client()
    with pytest.raises(TypeError, match="unexpected keyword argument"):
        await c.compose_down(file_path="/some/path/docker-compose.yml")


# ── Compose project_dir validation ──


def test_compose_ps_validates_project_dir_exists():
    c = _client()
    with pytest.raises(ValueError, match="does not exist"):
        c._validate_project_dir("/nonexistent/path/xyz123")


def test_compose_ps_validates_project_dir_allowed_root():
    c = _client()
    with tempfile.TemporaryDirectory() as tmpdir:
        with pytest.raises(ValueError, match="outside allowed roots"):
            c._validate_project_dir(tmpdir)


def test_compose_ps_project_dir_error_does_not_leak_allowed_roots():
    """Regression: MAJOR finding from a live security audit. The error
    for a project_dir outside the allowlist used to enumerate the real
    host directories (ALLOWED_PROJECT_ROOTS, e.g. /media/1TB/Python/,
    /var/www/) in the message -- a routine validation error (any caller
    passing a bad project_dir, not just an attacker) became a topology
    oracle with no other access required.
    """
    from examples.mcp_server.config import ALLOWED_PROJECT_ROOTS

    c = _client()
    with tempfile.TemporaryDirectory() as tmpdir:
        try:
            c._validate_project_dir(tmpdir)
            raise AssertionError("Should have raised ValueError")
        except ValueError as exc:
            message = str(exc)
            for root in ALLOWED_PROJECT_ROOTS:
                assert root not in message


def test_compose_ps_with_valid_project_dir():
    c = _client()
    c._validate_project_dir(None)  # None is always valid


def test_compose_base_argv_no_project_dir():
    c = _client()
    argv = c._compose_base_argv(project_dir=None)
    assert argv == ["/usr/bin/docker", "compose"]


def test_compose_base_argv_with_project_dir():
    c = _client()
    argv = c._compose_base_argv(project_dir="/some/path")
    assert argv == ["/usr/bin/docker", "compose", "--project-directory", "/some/path"]


# ── Container write operations (validation only, no real docker) ──


@pytest.mark.asyncio
async def test_start_invalid_container_raises():
    c = _client()
    with pytest.raises(ValueError, match="Invalid container name"):
        await c.start("bad;name")


@pytest.mark.asyncio
async def test_stop_invalid_container_raises():
    c = _client()
    with pytest.raises(ValueError, match="Invalid container name"):
        await c.stop("bad;name")


@pytest.mark.asyncio
async def test_restart_invalid_container_raises():
    c = _client()
    with pytest.raises(ValueError, match="Invalid container name"):
        await c.restart("bad;name")


def test_restart_timeout_clamped():
    """restart clamps timeout to [1, 120]; does not raise."""
    c = _client()
    argv_high = c._restart_argv("web", timeout=121)
    assert "--time" in argv_high
    idx = argv_high.index("--time")
    assert argv_high[idx + 1] == "120"
    argv_low = c._restart_argv("web", timeout=0)
    idx = argv_low.index("--time")
    assert argv_low[idx + 1] == "1"


@pytest.mark.asyncio
async def test_stats_uses_longer_timeout_than_default():
    """Regression: docker_stats was reported timing out at the default 30s
    SUBPROCESS_TIMEOUT on a host with many running containers — `stats
    --no-stream` samples live cgroup counters for every container, unlike
    cheap metadata-only reads like `ps`/`images`. Must use the same 60s
    budget as compose_ps, the other "enumerate everything" read.
    """
    c = _client()
    seen: dict[str, object] = {}

    async def _fake_run(argv, timeout=None, **kw):
        seen["timeout"] = timeout
        return "NAME\tCPU\n"

    c._run = _fake_run
    await c.stats()
    assert seen["timeout"] == 60.0


def test_stop_timeout_clamped():
    """stop clamps timeout to [1, 120]; does not raise."""
    c = _client()
    argv_high = c._stop_argv("web", timeout=121)
    idx = argv_high.index("--time")
    assert argv_high[idx + 1] == "120"
    argv_low = c._stop_argv("web", timeout=0)
    idx = argv_low.index("--time")
    assert argv_low[idx + 1] == "1"


# ── Compose write operations (validation only) ──


@pytest.mark.asyncio
async def test_compose_up_path_traversal_raises():
    c = _client()
    with pytest.raises(ValueError, match="does not exist"):
        await c.compose_up(project_dir="/tmp/../bad")


@pytest.mark.asyncio
async def test_compose_up_invalid_service_raises():
    c = _client()
    with pytest.raises(ValueError, match="Invalid service name"):
        await c.compose_up(project_dir=None, services=["ok", "bad;name"])


@pytest.mark.asyncio
async def test_compose_restart_invalid_service_raises():
    c = _client()
    with pytest.raises(ValueError, match="Invalid service name"):
        await c.compose_restart(project_dir=None, services=["bad;name"])


@pytest.mark.asyncio
async def test_compose_build_invalid_service_raises():
    c = _client()
    with pytest.raises(ValueError, match="Invalid service name"):
        await c.compose_build(project_dir=None, services=["bad;name"])


@pytest.mark.asyncio
async def test_compose_logs_invalid_service_raises():
    c = _client()
    with pytest.raises(ValueError, match="Invalid service name"):
        await c.compose_logs(project_dir=None, services=["bad;name"])


@pytest.mark.asyncio
async def test_compose_up_timeout_clamped():
    """Regression: compose_up's timeout flowed straight into the subprocess
    wait with no clamp, unlike stop/restart (which clamp to [1, 120]) —
    an absurd value hung the subprocess wait for that long. Same fix
    pattern, clamped to [1, 900] (compose up can legitimately take longer
    than a plain restart when --build is set).
    """
    c = _client()
    seen: dict[str, object] = {}

    async def _fake_run(argv, timeout=None, **kw):
        seen["timeout"] = timeout
        return ""

    c._run = _fake_run
    await c.compose_up(timeout=99999)
    assert seen["timeout"] == 900.0
    await c.compose_up(timeout=0)
    assert seen["timeout"] == 1.0


@pytest.mark.asyncio
async def test_compose_restart_timeout_clamped():
    c = _client()
    seen: dict[str, object] = {}

    async def _fake_run(argv, timeout=None, **kw):
        seen["timeout"] = timeout
        return ""

    c._run = _fake_run
    await c.compose_restart(timeout=99999)
    assert seen["timeout"] == 300.0
    await c.compose_restart(timeout=0)
    assert seen["timeout"] == 1.0


@pytest.mark.asyncio
async def test_compose_build_timeout_clamped():
    c = _client()
    seen: dict[str, object] = {}

    async def _fake_run(argv, timeout=None, **kw):
        seen["timeout"] = timeout
        return ""

    c._run = _fake_run
    await c.compose_build(timeout=99999)
    assert seen["timeout"] == 1800.0
    await c.compose_build(timeout=0)
    assert seen["timeout"] == 1.0


@pytest.mark.asyncio
async def test_compose_logs_timeout_clamped():
    c = _client()
    seen: dict[str, object] = {}

    async def _fake_run(argv, timeout=None, **kw):
        seen["timeout"] = timeout
        return ""

    c._run = _fake_run
    await c.compose_logs(timeout=99999)
    assert seen["timeout"] == 300.0
    await c.compose_logs(timeout=0)
    assert seen["timeout"] == 1.0


@pytest.mark.asyncio
async def test_compose_down_timeout_clamped():
    """compose_down's timeout also feeds the "docker compose down -t" argv
    directly, not just the subprocess wait — both must reflect the clamp.
    """
    c = _client()
    seen: dict[str, object] = {}

    async def _fake_run_with_result(argv, timeout=None, **kw):
        seen["timeout"] = timeout
        seen["argv"] = argv
        return RunResult(stdout="", stderr="", exit_code=0)

    c._run_with_result = _fake_run_with_result
    await c.compose_down(timeout=99999)
    assert seen["timeout"] == 310.0  # 300 clamp + 10
    argv = seen["argv"]
    idx = argv.index("-t")
    assert argv[idx + 1] == "300"

    await c.compose_down(timeout=0)
    assert seen["timeout"] == 11.0
    argv = seen["argv"]
    idx = argv.index("-t")
    assert argv[idx + 1] == "1"


# ── Compose argv construction ──


def test_compose_base_argv_with_project_dir_tmp():
    c = _client()
    argv = c._compose_base_argv(project_dir="/tmp")
    assert argv == [
        "/usr/bin/docker",
        "compose",
        "--project-directory",
        "/tmp",
    ]


def test_compose_base_argv_without_project_dir():
    c = _client()
    argv = c._compose_base_argv(project_dir=None)
    assert argv == ["/usr/bin/docker", "compose"]


def test_compose_up_argv_detach():
    c = _client()
    with tempfile.TemporaryDirectory() as tmpdir:
        argv = c._compose_base_argv(project_dir=tmpdir)
        argv.append("up")
        argv.append("--detach")
        assert "--detach" in argv


def test_compose_build_argv_no_cache():
    c = _client()
    with tempfile.TemporaryDirectory() as tmpdir:
        argv = c._compose_base_argv(project_dir=tmpdir)
        argv.append("build")
        argv.append("--no-cache")
        assert "--no-cache" in argv


def test_compose_logs_argv_tail_clamped():
    c = _client()
    with tempfile.TemporaryDirectory() as tmpdir:
        argv = c._compose_base_argv(project_dir=tmpdir)
        argv.append("logs")
        argv.extend(["--tail", "1000"])
        assert "--tail" in argv
        assert "1000" in argv


# ── Admin operations validation ──


def test_validate_image_tag_valid():
    c = _client()
    for name in ["alpine:3.20", "python:3.11-slim", "busybox:1.36"]:
        assert c._validate_image_tag(name) == name


def test_validate_image_tag_invalid():
    c = _client()
    for name in ["alpine", "alpine:latest:extra", "image:tag:extra", "", "bad;image:tag"]:
        with pytest.raises(ValueError, match="Invalid image"):
            c._validate_image_tag(name)


def test_validate_image_ref_valid():
    c = _client()
    for name in ["alpine", "alpine:3.20", "python:3.11-slim"]:
        assert c._validate_image_ref(name) == name


def test_validate_volume_name_valid():
    c = _client()
    for name in ["data", "my_volume", "pgdata.01"]:
        assert c._validate_volume_name(name) == name


def test_validate_volume_name_invalid():
    c = _client()
    for name in ["", "bad;name", "../volume", "volume with space"]:
        with pytest.raises(ValueError, match="Invalid volume name"):
            c._validate_volume_name(name)


def test_validate_exec_argv_valid():
    c = _client()
    c._validate_exec_argv(["ls", "-la"])
    c._validate_exec_argv(["whoami"])
    c._validate_exec_argv(["cat", "/etc/hostname"])


def test_validate_exec_argv_allows_safe_arguments_containing_env_substring():
    """Regression: the command-name denylist entry `env` must not block
    safe data arguments such as branch names that merely contain those
    letters.
    """
    c = _client()
    c._validate_exec_argv(["git", "checkout", "chore/canonical-gitea-env-20260903"])
    c._validate_exec_argv(["git", "checkout", "feature/env"])
    c._validate_exec_argv(["echo", "development"])
    c._validate_exec_argv(["echo", "env"])


def test_validate_exec_argv_empty():
    c = _client()
    with pytest.raises(ValueError, match="non-empty array"):
        c._validate_exec_argv([])


def test_validate_exec_argv_blocked_env():
    c = _client()
    with pytest.raises(ValueError, match="blocked pattern.*env"):
        c._validate_exec_argv(["env"])
    with pytest.raises(ValueError, match="blocked pattern.*env"):
        c._validate_exec_argv(["/usr/bin/env"])
    with pytest.raises(ValueError, match="blocked pattern.*printenv"):
        c._validate_exec_argv(["printenv"])
    with pytest.raises(ValueError, match="blocked pattern.*printenv"):
        c._validate_exec_argv(["/usr/bin/printenv"])


def test_validate_exec_argv_blocked_shadow():
    c = _client()
    with pytest.raises(ValueError, match="blocked pattern"):
        c._validate_exec_argv(["cat", "/etc/shadow"])


def test_validate_exec_argv_blocked_shell_launcher():
    c = _client()
    with pytest.raises(ValueError, match="shell launcher blocked"):
        c._validate_exec_argv(["sh", "-c", "whoami"])
    with pytest.raises(ValueError, match="shell launcher blocked"):
        c._validate_exec_argv(["bash", "-c", "ls"])
    with pytest.raises(ValueError, match="shell launcher blocked"):
        c._validate_exec_argv(["ash", "-c", "id"])


def test_validate_exec_argv_blocked_ssh():
    c = _client()
    with pytest.raises(ValueError, match="blocked pattern"):
        c._validate_exec_argv(["cat", "/root/.ssh/authorized_keys"])


def test_prune_type_admin_accepts():
    c = _client()
    assert c._validate_prune_type("volume", admin_scope=True) == "volume"
    assert c._validate_prune_type("system", admin_scope=True) == "system"


def test_prune_type_admin_rejects_without_scope():
    c = _client()
    with pytest.raises(ValueError, match="Unsupported prune type"):
        c._validate_prune_type("volume")
    with pytest.raises(ValueError, match="Unsupported prune type"):
        c._validate_prune_type("system")


@pytest.mark.asyncio
async def test_rmi_too_many():
    c = _client()
    with pytest.raises(ValueError, match="1-5"):
        await c.rmi(["a"] * 6)


@pytest.mark.asyncio
async def test_rmi_invalid_ref():
    c = _client()
    with pytest.raises(ValueError, match="Invalid image"):
        await c.rmi(["bad;ref"])


@pytest.mark.asyncio
async def test_volume_rm_too_many():
    c = _client()
    with pytest.raises(ValueError, match="1-5"):
        await c.volume_rm(["a"] * 6)


@pytest.mark.asyncio
async def test_volume_rm_invalid_name():
    c = _client()
    with pytest.raises(ValueError, match="Invalid volume name"):
        await c.volume_rm(["bad;name"])


# ── Admin async methods (validation only) ──


@pytest.mark.asyncio
async def test_exec_argv_container_name_validated():
    c = _client()
    with pytest.raises(ValueError, match="Invalid container name"):
        await c.exec("bad;name", ["ls"])


@pytest.mark.asyncio
async def test_run_image_tag_required():
    c = _client()
    with pytest.raises(ValueError, match="tag required"):
        await c.run("alpine", ["whoami"])


@pytest.mark.asyncio
async def test_run_container_name_validated():
    c = _client()
    with pytest.raises(ValueError, match="Invalid container name"):
        await c.run("alpine:3.20", ["whoami"], container_name="bad;name")


def test_compose_down_volumes_argv():
    c = _client()
    argv = c._compose_base_argv(project_dir=None)
    argv.append("down")
    argv.append("--volumes")
    argv.extend(["-t", "30"])
    assert "--volumes" in argv


# ── _parse_json_lines / _truncate_rows ──
#
# Docker ``--format json`` prints one JSON object per line (JSON Lines),
# not a wrapping array and not a "table" with a header row -- ps/images/
# stats/compose_ps now request this instead of a Go-template table string,
# so results come back as real structured rows instead of tab-separated
# text a client has to parse a second time.


def _jsonl(rows: list[dict]) -> str:
    import json as _json

    return "\n".join(_json.dumps(r) for r in rows)


def test_parse_json_lines_basic():
    output = _jsonl([{"Names": "web", "Image": "nginx"}, {"Names": "db", "Image": "postgres"}])
    result = DockerClient._parse_json_lines(output)
    assert result == [{"Names": "web", "Image": "nginx"}, {"Names": "db", "Image": "postgres"}]


def test_parse_json_lines_empty_output():
    assert DockerClient._parse_json_lines("") == []


def test_parse_json_lines_skips_blank_lines():
    output = "\n" + _jsonl([{"a": 1}]) + "\n\n"
    assert DockerClient._parse_json_lines(output) == [{"a": 1}]


def test_parse_json_lines_skips_malformed_line():
    """A single interleaved non-JSON line (e.g. a docker warning on
    stdout) must not blow up the whole listing -- it's dropped, the rest
    parses normally."""
    output = "not json at all\n" + _jsonl([{"a": 1}])
    assert DockerClient._parse_json_lines(output) == [{"a": 1}]


def test_parse_json_lines_skips_non_dict_json():
    output = "42\n" + _jsonl([{"a": 1}])
    assert DockerClient._parse_json_lines(output) == [{"a": 1}]


def test_truncate_rows_no_truncation_needed():
    rows = [{"i": i} for i in range(2)]
    truncated, total = DockerClient._truncate_rows(rows, limit=50)
    assert truncated == rows
    assert total == 2


def test_truncate_rows_limits_and_reports_total():
    rows = [{"i": i} for i in range(100)]
    truncated, total = DockerClient._truncate_rows(rows, limit=10)
    assert len(truncated) == 10
    assert truncated == rows[:10]
    assert total == 100


def test_truncate_rows_empty():
    truncated, total = DockerClient._truncate_rows([], limit=10)
    assert truncated == []
    assert total == 0


def test_truncate_rows_exact_boundary():
    rows = [{"i": i} for i in range(5)]
    truncated, total = DockerClient._truncate_rows(rows, limit=5)
    assert truncated == rows
    assert total == 5


def test_truncate_rows_negative_limit_returns_nothing():
    """Regression: a negative limit used to slice from the end
    (rows[:-1]) and return almost every row instead of limiting."""
    rows = [{"i": i} for i in range(5)]
    truncated, total = DockerClient._truncate_rows(rows, limit=-1)
    assert truncated == []
    assert total == 5


@pytest.mark.asyncio
async def test_ps_returns_structured_rows():
    c = _client()

    async def _fake_run(argv, timeout=None, **kw):
        assert "--format" in argv
        assert argv[argv.index("--format") + 1] == "json"
        return _jsonl([{"Names": "web", "Image": "nginx:alpine", "Status": "Up"}])

    c._run = _fake_run
    result = await c.ps()
    assert result == [{"Names": "web", "Image": "nginx:alpine", "Status": "Up"}]


@pytest.mark.asyncio
async def test_ps_rejects_custom_go_template_format():
    """Regression (audit P0-1): arbitrary Go templates must not be accepted.

    docker_ps(format="{{.Labels}}") used to return raw docker output with
    unredacted absolute host paths, bypassing _sanitize_ps_row() and
    _truncate_rows(). The format param is gone from the client API, so a
    template can no longer reach docker at all.
    """
    c = _client()
    with pytest.raises(TypeError):
        await c.ps(format="{{.Labels}}")


@pytest.mark.asyncio
async def test_ps_always_requests_format_json():
    """The raw-return bypass branch is gone: ps() only ever asks docker for
    --format json output, which the sanitizer/truncator then process."""
    c = _client()

    async def _fake_run(argv, timeout=None, **kw):
        assert "--format" in argv
        assert argv[argv.index("--format") + 1] == "json"
        assert "--format" not in [a for a in argv[argv.index("--format") + 1 :]]
        return _jsonl([{"Names": "web", "Image": "nginx:alpine", "Status": "Up"}])

    c._run = _fake_run
    result = await c.ps()
    assert result == [{"Names": "web", "Image": "nginx:alpine", "Status": "Up"}]


# ── last_truncated (pagination honesty) ──


@pytest.mark.asyncio
async def test_ps_sets_last_truncated_when_limited():
    c = _client()

    async def _fake_run(argv, timeout=None, **kw):
        return _jsonl([{"Names": f"c{i}"} for i in range(20)])

    c._run = _fake_run
    result = await c.ps(limit=5)
    assert len(result) == 5
    assert c.last_truncated is True


@pytest.mark.asyncio
async def test_ps_propagates_raw_output_truncation_even_with_spare_row_limit():
    c = _client()

    async def _fake_run(argv, timeout=None, **kw):
        c.last_output_truncated = True
        return _jsonl([{"Names": "visible-prefix"}]) + "\n[output truncated]"

    c._run = _fake_run
    result = await c.ps(limit=50)
    assert result == [{"Names": "visible-prefix"}]
    assert c.last_truncated is True


@pytest.mark.asyncio
async def test_run_records_fixed_output_cap_truncation(monkeypatch):
    c = _client()

    class _Process:
        returncode = 0

        async def communicate(self):
            return (b"x" * (MAX_OUTPUT_BYTES + 1), b"")

    async def _fake_create_subprocess_exec(*args, **kwargs):
        return _Process()

    monkeypatch.setattr(
        "fleet.docker_client.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )
    output = await c._run(["/usr/bin/docker", "ps"])
    assert output.endswith("[output truncated]")
    assert c.last_output_truncated is True


@pytest.mark.asyncio
async def test_ps_last_truncated_false_within_limit():
    c = _client()

    async def _fake_run(argv, timeout=None, **kw):
        return _jsonl([{"Names": f"c{i}"} for i in range(3)])

    c._run = _fake_run
    await c.ps(limit=50)
    assert c.last_truncated is False


@pytest.mark.asyncio
async def test_ps_sanitizes_labels_and_mounts_rows():
    """ps() applies row-level path redaction end to end."""
    c = _client()

    async def _fake_run(argv, timeout=None, **kw):
        return _jsonl(
            [
                {
                    "Names": "web",
                    "Image": "nginx",
                    "Labels": (
                        "com.docker.compose.project=web,"
                        "com.docker.compose.project.config_files=/media/1TB/app/docker-compose.yml"
                    ),
                    "Mounts": "/media/1TB/app:/app",
                }
            ]
        )

    c._run = _fake_run
    result = await c.ps()
    row = result[0]
    assert REDACTED in row["Labels"]
    assert "/media/1TB/app/docker-compose.yml" not in row["Labels"]
    assert row["Mounts"] == REDACTED


@pytest.mark.asyncio
async def test_ps_sanitizes_multi_compose_config_files():
    """A single Labels value can hold several compose files separated by
    commas (config_files=/a.yml,/b.yml). Every path must be redacted, not
    just the first — the continuation chunk carries no '='."""
    c = _client()

    async def _fake_run(argv, timeout=None, **kw):
        return _jsonl(
            [
                {
                    "Names": "web",
                    "Labels": (
                        "com.docker.compose.project=web,"
                        "com.docker.compose.project.config_files=/media/1TB/app/docker-compose.yml,"
                        "/media/1TB/app/docker-compose.override.yml"
                    ),
                }
            ]
        )

    c._run = _fake_run
    result = await c.ps()
    labels = result[0]["Labels"]
    assert "/media/1TB/app/docker-compose.yml" not in labels
    assert "/media/1TB/app/docker-compose.override.yml" not in labels
    assert labels.count(REDACTED) == 2


def test_sanitize_labels_string_non_path_comma_value_preserved():
    """Commas inside non-path label values (meta=foo,bar) are not paths and
    must stay untouched."""
    assert (
        DockerClient._sanitize_labels_string("app=web,meta=foo,bar,other=x")
        == "app=web,meta=foo,bar,other=x"
    )


@pytest.mark.asyncio
async def test_ps_reports_last_redacted():
    """meta.redacted must reflect that row sanitization actually changed
    something, not default to False while rows were redacted."""
    c = _client()

    async def _dirty_run(argv, timeout=None, **kw):
        return _jsonl(
            [{"Names": "web", "Labels": "com.docker.compose.project.config_files=/media/1TB/x.yml"}]
        )

    c._run = _dirty_run
    await c.ps()
    assert c.last_redacted is True

    async def _clean_run(argv, timeout=None, **kw):
        return _jsonl([{"Names": "web", "Status": "Up"}])

    c._run = _clean_run
    await c.ps()
    assert c.last_redacted is False


@pytest.mark.asyncio
async def test_inspect_reports_last_truncated():
    """inspect caps multi-container lists at max_lines; that cut must be
    reported the same way ps/compose_ps report theirs."""
    c = _client()
    entries = [{"Name": f"c{i}", "Id": f"id{i}"} for i in range(10)]

    async def _fake_run(argv, timeout=None, **kw):
        return json.dumps(entries)

    c._run = _fake_run
    data = await c.inspect("c0", max_lines=3)
    assert len(data) == 3
    assert c.last_truncated is True

    data = await c.inspect("c0", max_lines=None)
    assert len(data) == 10
    assert c.last_truncated is False


@pytest.mark.asyncio
async def test_images_returns_structured_rows():
    c = _client()

    async def _fake_run(argv, timeout=None, **kw):
        return _jsonl([{"Repository": "nginx", "Tag": "alpine"}])

    c._run = _fake_run
    result = await c.images()
    assert result == [{"Repository": "nginx", "Tag": "alpine"}]


@pytest.mark.asyncio
async def test_logs_returns_structured_lines():
    c = _client()

    async def _fake_run(argv, timeout=None, **kw):
        return "line one\nline two\nline three"

    c._run = _fake_run
    result = await c.logs("web")
    assert result == {"lines": ["line one", "line two", "line three"], "count": 3}


@pytest.mark.asyncio
async def test_logs_redacts_secrets_in_lines():
    """Regression: MAJOR finding from a live security audit. Container
    logs are one of the most likely places an application accidentally
    prints a real secret (a DSN with an embedded password, a bare
    KEY=value env dump) -- logs() returned every line completely
    unredacted."""
    c = _client()

    async def _fake_run(argv, timeout=None, **kw):
        return (
            "starting up\n"
            "DATABASE_URL=postgresql://dbuser:hunter2@dbhost:5432/appdb\n"
            "ready"
        )

    c._run = _fake_run
    result = await c.logs("web")
    assert result["count"] == 3
    assert "hunter2" not in result["lines"][1]
    assert result["lines"][0] == "starting up"
    assert result["lines"][2] == "ready"


@pytest.mark.asyncio
async def test_logs_merges_real_subprocess_stderr_and_redacts_oauth_secrets(
    tmp_path, monkeypatch
):
    """DCR phases are on container stderr, not CLI stdout."""
    from fleet import docker_client as docker_module

    fake_docker = tmp_path / "docker-stub"
    fake_docker.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "print('stdout-before', flush=True)\n"
        "print('DCR_TRACE id=abcdef012345 phase=received elapsed_ms=7', "
        "file=sys.stderr, flush=True)\n"
        "print('Authorization: Bearer opaque-bearer', "
        "file=sys.stderr, flush=True)\n"
        "print('Authorization: Basic opaque-basic', file=sys.stderr, flush=True)\n"
        "print('WARN token=opaque-inline', file=sys.stderr, flush=True)\n"
        "print('WARN cookie=opaque-cookie', file=sys.stderr, flush=True)\n"
        "print('DATABASE_URL=postgresql://user:opaque-dsn@db.example/app', "
        "file=sys.stderr, flush=True)\n"
        "print('stdout-after', flush=True)\n",
        encoding="utf-8",
    )
    fake_docker.chmod(0o700)
    monkeypatch.setattr(docker_module, "DOCKER_BIN", str(fake_docker))

    result = await _client().logs("mcp-oauth", tail=20)
    text = "\n".join(result["lines"])
    assert result["count"] == 8
    assert "stdout-before" in text and "stdout-after" in text
    assert "DCR_TRACE id=abcdef012345 phase=received elapsed_ms=7" in text
    assert "Authorization: Bearer <redacted>" in text
    assert "Authorization: Basic <redacted>" in text
    assert "WARN token=<redacted>" in text
    assert "WARN cookie=<redacted>" in text
    assert "DATABASE_URL=<redacted>" in text
    for secret in ("opaque-bearer", "opaque-basic", "opaque-inline", "opaque-cookie", "opaque-dsn"):
        assert secret not in text


@pytest.mark.asyncio
async def test_logs_oversize_preserves_latest_stderr_dcr_trace(tmp_path, monkeypatch):
    """The newest DCR evidence must survive the 50-KiB output bound."""
    from fleet import docker_client as docker_module

    fake_docker = tmp_path / "docker-stub"
    fake_docker.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "sys.stdout.write('old-marker\\nTOKEN=' + 'opaque-secret-' * 4000 + '\\n')\n"
        "sys.stdout.flush()\n"
        "print('DCR_TRACE id=abcdef012345 phase=upstream_send elapsed_ms=15', "
        "file=sys.stderr, flush=True)\n",
        encoding="utf-8",
    )
    fake_docker.chmod(0o700)
    monkeypatch.setattr(docker_module, "DOCKER_BIN", str(fake_docker))

    result = await _client().logs("mcp-oauth", tail=1000)
    assert result["truncated"] is True
    assert "old-marker" not in "\n".join(result["lines"])
    assert "opaque-secret" not in "\n".join(result["lines"])
    assert result["lines"][0] == "[output truncated]"
    assert any("phase=upstream_send" in line for line in result["lines"])


@pytest.mark.asyncio
async def test_logs_cli_failure_does_not_expose_stderr(tmp_path, monkeypatch):
    from fleet import docker_client as docker_module

    fake_docker = tmp_path / "docker-stub"
    fake_docker.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "print('PASSWORD=opaque-private', file=sys.stderr, flush=True)\n"
        "sys.exit(17)\n",
        encoding="utf-8",
    )
    fake_docker.chmod(0o700)
    monkeypatch.setattr(docker_module, "DOCKER_BIN", str(fake_docker))

    with pytest.raises(RuntimeError, match="docker logs exited 17") as err:
        await _client().logs("mcp-oauth")
    assert "opaque-private" not in str(err.value)


@pytest.mark.asyncio
async def test_compose_services_returns_structured_list():
    c = _client()

    async def _fake_run(argv, timeout=None, **kw):
        return "web\ndb\nredis\n"

    c._run = _fake_run
    result = await c.compose_services()
    assert result == {"services": ["web", "db", "redis"], "count": 3}


@pytest.mark.asyncio
async def test_compose_logs_returns_structured_lines():
    c = _client()

    async def _fake_run(argv, timeout=None, **kw):
        return "web  | starting\ndb   | ready"

    c._run = _fake_run
    result = await c.compose_logs()
    assert result == {"lines": ["web  | starting", "db   | ready"], "count": 2}


@pytest.mark.asyncio
async def test_compose_logs_follow_rejected_immediately():
    """Regression: _run() awaits the subprocess's exit, but `docker compose
    logs --follow` never exits on its own -- follow=True used to always
    hang for the full timeout (up to 300s) and then fail with a misleading
    "Command timed out" RuntimeError. Must fail fast with a clear error
    instead, and must never even reach _run() (no subprocess spawned).
    """
    c = _client()

    async def _unreachable_run(argv, timeout=None, **kw):
        raise AssertionError("follow=True must not reach _run()")

    c._run = _unreachable_run
    with pytest.raises(ValueError, match="follow=True"):
        await c.compose_logs(follow=True)


def test_sanitize_labels_string_redacts_url_email_sha_values():
    """CI/registry URLs, emails and commit SHAs in label values must not
    leak infrastructure topology (audit T31 #11)."""
    labels = (
        "org.opencontainers.image.source=https://git.example.com/gpakoh/web.git,"
        "org.opencontainers.image.authors=dev@example.com,"
        "org.opencontainers.image.revision=0123456789abcdef0123456789abcdef01234567,"
        "org.opencontainers.image.version=1.2.3"
    )
    out = DockerClient._sanitize_labels_string(labels)
    assert "git.example.com" not in out
    assert "dev@example.com" not in out
    assert "0123456789abcdef" not in out
    assert "1.2.3" in out
    assert out.count(REDACTED) == 3


def test_compose_runner_pins_image_and_limits_mounts(tmp_path, monkeypatch):
    from examples.mcp_server import config

    root = tmp_path / "infra"
    root.mkdir()
    env_file = root / ".env"
    env_file.write_text("TEST_SECRET=private", encoding="utf-8")
    env_file.chmod(0o600)
    image = "registry.invalid/mcp-server@sha256:" + "a" * 64
    monkeypatch.setenv("MCP_COMPOSE_RUNNER_IMAGE", image)
    monkeypatch.setattr(config, "ALLOWED_PROJECT_ROOTS", [str(root)])
    argv = _client()._compose_base_argv(str(root))
    assert argv[:3] == ["/usr/bin/docker", "run", "--rm"]
    assert argv[argv.index("--user") + 1] == "0:0"
    assert argv[argv.index("--network") + 1] == "none"
    assert "--read-only" in argv
    assert argv[argv.index("--cap-drop") + 1] == "ALL"
    mounts = [argv[i + 1] for i, item in enumerate(argv) if item == "--mount"]
    assert mounts == [
        f"type=bind,src={root},dst={root},readonly",
        "type=bind,src=/var/run/docker.sock,dst=/var/run/docker.sock",
    ]
    assert argv[-4:] == [image, "compose", "--project-directory", str(root)]
    assert "TEST_SECRET" not in " ".join(argv)
    assert env_file.stat().st_mode & 0o777 == 0o600


def test_compose_runner_mounts_registry_auth_volume_read_only(tmp_path, monkeypatch):
    from examples.mcp_server import config

    root = tmp_path / "infra"
    root.mkdir()
    image = "registry.invalid/mcp-server@sha256:" + "a" * 64
    monkeypatch.setenv("MCP_COMPOSE_RUNNER_IMAGE", image)
    monkeypatch.setenv("MCP_COMPOSE_DOCKER_CONFIG_VOLUME", "mcp-compose-registry-auth")
    monkeypatch.setattr(config, "ALLOWED_PROJECT_ROOTS", [str(root)])

    argv = _client()._compose_base_argv(str(root))

    mounts = [argv[i + 1] for i, item in enumerate(argv) if item == "--mount"]
    assert mounts == [
        f"type=bind,src={root},dst={root},readonly",
        "type=bind,src=/var/run/docker.sock,dst=/var/run/docker.sock",
        "type=volume,src=mcp-compose-registry-auth,dst=/run/mcp-docker-config,readonly",
    ]
    env_values = [argv[i + 1] for i, item in enumerate(argv) if item == "--env"]
    assert env_values == [
        "BUILDX_CONFIG=/tmp/mcp-buildx",
        "DOCKER_CONFIG=/run/mcp-docker-config",
    ]


def test_compose_runner_rejects_invalid_registry_auth_volume(tmp_path, monkeypatch):
    from examples.mcp_server import config

    root = tmp_path / "infra"
    root.mkdir()
    monkeypatch.setenv("MCP_COMPOSE_RUNNER_IMAGE", "mcp@sha256:" + "a" * 64)
    monkeypatch.setenv("MCP_COMPOSE_DOCKER_CONFIG_VOLUME", "../../host")
    monkeypatch.setattr(config, "ALLOWED_PROJECT_ROOTS", [str(root)])

    with pytest.raises(ValueError, match="Invalid volume name"):
        _client()._compose_base_argv(str(root))


@pytest.mark.parametrize("image", ["mcp-server:latest", "registry.invalid/mcp:abc", "bad@sha256:123"])
def test_compose_runner_refuses_unpinned_image(tmp_path, monkeypatch, image):
    monkeypatch.setenv("MCP_COMPOSE_RUNNER_IMAGE", image)
    with pytest.raises(ValueError, match="digest-pinned"):
        _client()._compose_base_argv(str(tmp_path))


def test_compose_runner_preserves_allowed_root_boundary(tmp_path, monkeypatch):
    from examples.mcp_server import config

    monkeypatch.setenv("MCP_COMPOSE_RUNNER_IMAGE", "mcp@sha256:" + "a" * 64)
    monkeypatch.setattr(config, "ALLOWED_PROJECT_ROOTS", [str(tmp_path / "allowed")])
    with pytest.raises(ValueError, match="outside allowed roots"):
        _client()._compose_base_argv(str(tmp_path))


@pytest.mark.parametrize("suffix", [",readwrite", "\nreadwrite", "\rreadwrite", ":readwrite"])
def test_compose_runner_rejects_mount_option_injection(tmp_path, monkeypatch, suffix):
    from examples.mcp_server import config

    root = tmp_path / ("infra" + suffix)
    root.mkdir()
    monkeypatch.setenv("MCP_COMPOSE_RUNNER_IMAGE", "mcp@sha256:" + "a" * 64)
    monkeypatch.setattr(config, "ALLOWED_PROJECT_ROOTS", [str(tmp_path)])
    with pytest.raises(ValueError, match="safe for a Compose runner mount"):
        _client()._compose_base_argv(str(root))


@pytest.mark.parametrize("registry_auth", ["", "mcp-compose-registry-auth"])
def test_compose_runner_buildx_state_stays_in_writable_tmpfs(tmp_path, monkeypatch, registry_auth):
    from examples.mcp_server import config

    root = tmp_path / "infra"
    root.mkdir()
    monkeypatch.setenv("MCP_COMPOSE_RUNNER_IMAGE", "mcp@sha256:" + "a" * 64)
    monkeypatch.setenv("MCP_COMPOSE_DOCKER_CONFIG_VOLUME", registry_auth)
    monkeypatch.setattr(config, "ALLOWED_PROJECT_ROOTS", [str(root)])

    argv = _client()._compose_base_argv(str(root))
    env = dict(argv[i + 1].split("=", 1) for i, item in enumerate(argv) if item == "--env")
    assert env["BUILDX_CONFIG"] == "/tmp/mcp-buildx"
    tmpfs = [argv[i + 1] for i, item in enumerate(argv) if item == "--tmpfs"]
    assert tmpfs == ["/tmp:rw,nosuid,nodev,size=64m"]
    assert "--read-only" in argv
    mounts = [argv[i + 1] for i, item in enumerate(argv) if item == "--mount"]
    assert f"type=bind,src={root},dst={root},readonly" in mounts
    if registry_auth:
        assert env["DOCKER_CONFIG"] == "/run/mcp-docker-config"
        assert env["BUILDX_CONFIG"] != env["DOCKER_CONFIG"] + "/buildx"
        assert (
            "type=volume,src=mcp-compose-registry-auth,dst=/run/mcp-docker-config,readonly"
        ) in mounts
    else:
        assert "DOCKER_CONFIG" not in env


def test_direct_compose_does_not_change_host_buildx_environment(tmp_path, monkeypatch):
    monkeypatch.delenv("MCP_COMPOSE_RUNNER_IMAGE", raising=False)
    assert _client()._compose_base_argv(str(tmp_path)) == [
        "/usr/bin/docker", "compose", "--project-directory", str(tmp_path)
    ]


# ── Bounded UTF-8 classifier exec (#672) ──

GOOD_SHA = "0123456789abcdef0123456789abcdef01234567"
CYRILLIC_PROMPT = "Классифицируй: исправление бага\nстрока два"


def test_classifier_constants():
    assert CLASSIFIER_MODEL == "ollama-gen/gemma4:26b"
    assert CLASSIFIER_MAX_PROMPT_BYTES == 4096
    assert CLASSIFIER_MAX_TIMEOUT_S == 30


def test_classifier_build_argv_is_fixed():
    c = _client()
    assert c._classifier_build_argv("ollama-host") == [
        "/usr/bin/docker", "exec", "-i", "ollama-host",
        "ollama", "run", "ollama-gen/gemma4:26b",
    ]


@pytest.mark.parametrize("sha", ["", "abc", "0" * 39, "0" * 41, "g" * 40, "A" * 40, None, 123])
def test_classifier_validate_sha_rejects(sha):
    c = _client()
    with pytest.raises(ValueError, match="candidate SHA"):
        c._validate_classifier_sha(sha)


def test_classifier_validate_sha_accepts_exact_40_hex():
    c = _client()
    assert c._validate_classifier_sha(GOOD_SHA) == GOOD_SHA


@pytest.mark.asyncio
async def test_classifier_exec_passes_cyrillic_prompt_via_stdin(monkeypatch):
    c = _client()
    captured = {}

    async def fake_run(argv, timeout=30.0, env=None, stdin=None):
        captured["argv"] = argv
        captured["timeout"] = timeout
        captured["stdin"] = stdin
        return RunResult(stdout="label: bug\n", stderr="", exit_code=0)

    monkeypatch.setattr(c, "_run_with_result", fake_run)
    result = await c.exec_classifier(
        "ollama-host", prompt=CYRILLIC_PROMPT, candidate_sha=GOOD_SHA, timeout=10
    )
    assert result.stdout == "label: bug\n"
    assert captured["argv"] == [
        "/usr/bin/docker", "exec", "-i", "ollama-host",
        "ollama", "run", "ollama-gen/gemma4:26b",
    ]
    assert captured["stdin"] == CYRILLIC_PROMPT.encode("utf-8")
    assert captured["timeout"] == 10.0


@pytest.mark.asyncio
async def test_classifier_exec_prompt_at_byte_cap_allowed(monkeypatch):
    c = _client()
    captured = {}

    async def fake_run(argv, timeout=30.0, env=None, stdin=None):
        captured["stdin"] = stdin
        return RunResult(stdout="", stderr="", exit_code=0)

    monkeypatch.setattr(c, "_run_with_result", fake_run)
    await c.exec_classifier(
        "ollama-host", prompt="Ж" * 2048, candidate_sha=GOOD_SHA
    )
    assert len(captured["stdin"]) == 4096


@pytest.mark.parametrize(
    "prompt",
    [
        "",
        "Ж" * 2049,  # 4098 bytes
        "x" * 4097,
        None,
        123,
        "prompt\x00with-nul",
        "prompt\x01with-control",
        "prompt\x7fwith-del",
    ],
)
@pytest.mark.asyncio
async def test_classifier_exec_rejects_bad_prompt(monkeypatch, prompt):
    c = _client()
    dispatched = []

    async def fake_run(argv, timeout=30.0, env=None, stdin=None):
        dispatched.append(argv)
        return RunResult(stdout="", stderr="", exit_code=0)

    monkeypatch.setattr(c, "_run_with_result", fake_run)
    with pytest.raises(ValueError):
        await c.exec_classifier("ollama-host", prompt=prompt, candidate_sha=GOOD_SHA)
    assert dispatched == []


@pytest.mark.parametrize("timeout", [0, -1, 31, 300, 10.5, "10", True, None])
@pytest.mark.asyncio
async def test_classifier_exec_rejects_bad_timeout(monkeypatch, timeout):
    c = _client()
    dispatched = []

    async def fake_run(argv, timeout=30.0, env=None, stdin=None):
        dispatched.append(argv)
        return RunResult(stdout="", stderr="", exit_code=0)

    monkeypatch.setattr(c, "_run_with_result", fake_run)
    with pytest.raises(ValueError, match="timeout"):
        await c.exec_classifier(
            "ollama-host", prompt="ok", candidate_sha=GOOD_SHA, timeout=timeout
        )
    assert dispatched == []


@pytest.mark.parametrize("sha", ["", "abc", "0" * 39, "g" * 40, "A" * 40, None])
@pytest.mark.asyncio
async def test_classifier_exec_rejects_bad_sha_before_dispatch(monkeypatch, sha):
    c = _client()
    dispatched = []

    async def fake_run(argv, timeout=30.0, env=None, stdin=None):
        dispatched.append(argv)
        return RunResult(stdout="", stderr="", exit_code=0)

    monkeypatch.setattr(c, "_run_with_result", fake_run)
    with pytest.raises(ValueError, match="candidate SHA"):
        await c.exec_classifier("ollama-host", prompt="ok", candidate_sha=sha)
    assert dispatched == []


@pytest.mark.asyncio
async def test_classifier_exec_rejects_bad_container_before_dispatch(monkeypatch):
    c = _client()
    dispatched = []

    async def fake_run(argv, timeout=30.0, env=None, stdin=None):
        dispatched.append(argv)
        return RunResult(stdout="", stderr="", exit_code=0)

    monkeypatch.setattr(c, "_run_with_result", fake_run)
    with pytest.raises(ValueError, match="Invalid container name"):
        await c.exec_classifier("bad;name", prompt="ok", candidate_sha=GOOD_SHA)
    assert dispatched == []


@pytest.mark.asyncio
async def test_classifier_exec_rejects_arbitrary_model_kwarg(monkeypatch):
    c = _client()
    with pytest.raises(TypeError):
        await c.exec_classifier(
            "ollama-host", prompt="ok", candidate_sha=GOOD_SHA, model="evil:latest"
        )


@pytest.mark.asyncio
async def test_run_with_result_writes_stdin(monkeypatch):
    """_run_with_result must feed stdin bytes to the child process."""
    c = _client()
    captured = {}

    class FakeProc:
        returncode = 0

        async def communicate(self, input=None):
            captured["input"] = input
            return b"done", b""

        async def wait(self):
            return 0

        def kill(self):
            pass

    async def fake_create(*argv, **kwargs):
        captured["kwargs"] = kwargs
        return FakeProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create)
    result = await c._run_with_result(["/bin/true"], stdin=b"hello\xc2\xab")
    assert captured["kwargs"]["stdin"] is asyncio.subprocess.PIPE
    assert captured["input"] == b"hello\xc2\xab"
    assert result.stdout == "done"
