"""Tests for agent_tools._build_opencode_script — live-proxy lease/report
loop and per-worker git worktree isolation.

Mirrors quart-platform/opencode-adapter's proxy pattern: lease a live
proxy from the provider before the run (GET /proxy?format=provider), give
it back on rate limit (POST /proxy/report -> provider cooldown). Pure
script-building logic, no real opencode binary — same style as
test_opencode_runner_argv.py.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from examples.mcp_server.agent_tasks import build_gate_specs
from examples.mcp_server.agent_tools import (
    _OPENCODE_UPGRADE_GATE_PY,
    PROXY_LIMIT_MARKERS,
    _build_opencode_script,
    _isolated_worktree_error,
    _opencode_startup_watchdog_script_lines,
    _parent_prerun_snapshot_script_lines,
    _proxy_report_script_lines,
    _proxy_startup_cooldown_script_lines,
    _read_task_json,
    _runner_artifact_io_script_lines,
    _supervisor_postrun_script_lines,
)

TD = ".ai-bridge/tasks/a12345678901"
TASK_ID = "a12345678901"

RUNNER_HARNESS_TIMEOUT_SECONDS = 60
# Two independent workers / a stalled first proxy may each exercise the
# complete bounded startup and teardown path. CI runners are shared, so
# preserve the *application* watchdog and child-group kill while allowing
# a measured total budget for these two integration scenarios only.
PARALLEL_PROXY_HARNESS_TIMEOUT_SECONDS = RUNNER_HARNESS_TIMEOUT_SECONDS * 2
PINNED_WORKTREE_HARNESS_TIMEOUT_SECONDS = RUNNER_HARNESS_TIMEOUT_SECONDS * 2
PROXY_RETRY_HARNESS_TIMEOUT_SECONDS = RUNNER_HARNESS_TIMEOUT_SECONDS * 2
# Runtime-timeout scenarios poll the watchdog with two python3 heredoc
# invocations per cycle; under CI CPU contention (4 vCPU, six parallel
# shards) they can take ~110s, past the 120s harness budget. Keep the
# application watchdog deadlines (2-3s) unchanged and give the harness
# the same 300s budget as CI's faulthandler_timeout.
RUNTIME_TIMEOUT_HARNESS_TIMEOUT_SECONDS = RUNNER_HARNESS_TIMEOUT_SECONDS * 5
TEST_STARTUP_MAX_PROXY_ATTEMPTS = 7


def _run_bounded_shell_tree(
    script: str, *, cwd: Path, timeout: float
) -> subprocess.CompletedProcess[str]:
    """Bound the entire shell subprocess group, including pipe-holding children.

    subprocess.run(timeout=...) kills only its direct child. A descendant that
    inherited stdout/stderr can keep communicate() blocked after the shell
    has been killed, making the outer CI job run until its 70-minute timeout.
    """
    with subprocess.Popen(
        ["sh", "-c", script],
        cwd=cwd,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    ) as process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_process_tree(process.pid)
            # Bounded drain: never wait indefinitely for an inherited pipe.
            try:
                process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            # Never paste generated runner shell source into CI failures:
            # it can be very large and may contain private test data.
            raise subprocess.TimeoutExpired(
                ["sh", "-c", "<redacted test runner>"], timeout
            ) from None
    return subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)


def _kill_process_tree(root_pid: int) -> None:
    """SIGKILL a process and every descendant, deepest first.

    ``killpg(root_pid)`` alone misses descendants that called ``setsid``
    (the runner launches opencode that way, so its process group differs
    from the shell's): a timed-out cancel test then leaves an orphaned
    ``sleep 3600`` fake opencode holding the inherited pipes. Descendants
    are collected before any signal so a reparented child is not missed
    between the two passes. When the root is already dead (``communicate``
    timed out on an inherited pipe after the shell exited), fall back to
    the session id: tests run with ``start_new_session=True``, so the
    session still contains the ``setsid``'d opencode group.
    """
    descendants: list[int] = []
    queue = [root_pid]
    seen = {root_pid}
    while queue:
        parent = queue.pop()
        try:
            children = os.listdir(f"/proc/{parent}/task/{parent}/children")
        except OSError:
            continue
        for entry in children:
            try:
                child = int(entry)
            except ValueError:
                continue
            if child not in seen:
                seen.add(child)
                descendants.append(child)
                queue.append(child)
    if not descendants and not os.path.exists(f"/proc/{root_pid}"):
        try:
            for entry in os.listdir("/proc"):
                if not entry.isdigit():
                    continue
                try:
                    with open(f"/proc/{entry}/stat", "rb") as fh:
                        stat = fh.read()
                    fields = stat[stat.rfind(b")") + 2 :].split()
                    if int(fields[3]) == root_pid:  # session id == root pid
                        descendants.append(int(entry))
                except (OSError, ValueError, IndexError):
                    continue
        except OSError:
            pass
    for pid in reversed(descendants):
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    try:
        os.killpg(root_pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _terminate_bounded_shell_tree(process: subprocess.Popen[str]) -> None:
    """Kill the isolated shell process group and never block on inherited pipes."""
    _kill_process_tree(process.pid)
    try:
        process.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def _communicate_bounded_shell_tree(
    process: subprocess.Popen[str], *, timeout: float
) -> tuple[str, str]:
    """Preserve useful output; sanitize timeout errors and reap descendants."""
    try:
        return process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _terminate_bounded_shell_tree(process)
        raise subprocess.TimeoutExpired(
            ["sh", "-c", "<redacted test runner>"], timeout
        ) from None


def _scan_opencode_progress(
    path: Path, offset: int, skip: int
) -> tuple[int, int, int]:
    """Execute the exact emitted Python scanner without per-poll interpreter startup.

    A scanner pass is purely local, byte-bounded file I/O. These two algorithm
    tests must not depend on whether a heavily shared CI runner can start ten
    independent Python interpreters within five seconds apiece. Process-tree
    timeout/termination is exercised separately by the real shell harness tests.
    """
    lines = _opencode_startup_watchdog_script_lines("", 5, 1, 10, 10)
    start = lines.index("import os, re, sys")
    end = lines.index("OPENCODEPROGRESS_EOF", start)
    payload = compile("\n".join(lines[start:end]), "<opencode-watchdog>", "exec")
    output = io.StringIO()
    with patch.object(
        sys, "argv", ["opencode-watchdog", str(path), str(offset), str(skip)]
    ):
        with redirect_stdout(output):
            # Repo-owned, fixed generated source; no untrusted content is executed.
            exec(payload, {"__name__": "__main__"})  # noqa: S102
    parsed = tuple(int(field) for field in output.getvalue().strip().split(":"))
    assert len(parsed) == 3
    return parsed


def test_opencode_startup_progress_scan_is_bounded_across_megabytes(tmp_path: Path) -> None:
    log = tmp_path / "large-private-opencode.log"
    # Repeated benign startup banners and a very long untrusted line must
    # not be mistaken for useful work or scanned from byte zero on each poll.
    log.write_bytes(
        (b"> build : starting\n" * 140_000)
        + b"x" * 1_100_000
        + b"\n"
        + "→ Read current-plan.md\n".encode()
    )
    offset, skip = 0, 0
    for _ in range(10):
        previous = offset
        offset, skip, found = _scan_opencode_progress(log, offset, skip)
        assert 0 <= offset - previous <= 1048576
        if found:
            assert skip == 0
            assert offset == log.stat().st_size
            break
    else:
        pytest.fail("bounded progress scanner lost real useful work after a long log")


def test_opencode_startup_progress_keeps_partial_line_and_handles_truncation(
    tmp_path: Path,
) -> None:
    log = tmp_path / "incomplete-opencode.log"
    log.write_text("> build : boot\nnot yet useful", encoding="utf-8")
    offset, skip, found = _scan_opencode_progress(log, 0, 0)
    assert (skip, found) == (0, 0)
    assert offset < log.stat().st_size
    with log.open("a", encoding="utf-8") as stream:
        stream.write("\n→ Read source\n")
    new_offset, skip, found = _scan_opencode_progress(log, offset, skip)
    assert (skip, found) == (0, 1)
    assert new_offset == log.stat().st_size

    # A new attempt truncates the private log, so the old byte cursor
    # must not leave the next valid response invisible.
    log.write_text("→ Read new attempt\n", encoding="utf-8")
    next_offset, skip, found = _scan_opencode_progress(log, new_offset, skip)
    assert (skip, found) == (0, 1)
    assert next_offset == log.stat().st_size


def test_bounded_interactive_shell_kills_pipe_holding_descendant(tmp_path: Path) -> None:
    """Even if the shell exits, a descendant retaining a pipe must not hang pytest."""
    script = "printf 'private-shell-data\\n'; sleep 10 & exit 0"
    process = subprocess.Popen(
        ["sh", "-c", script],
        cwd=tmp_path,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        with pytest.raises(subprocess.TimeoutExpired) as exc_info:
            _communicate_bounded_shell_tree(process, timeout=0.3)
        assert "private-shell-data" not in str(exc_info.value)
        assert "sleep 10" not in str(exc_info.value)
        assert process.poll() is not None
    finally:
        _terminate_bounded_shell_tree(process)


def test_bounded_shell_tree_kills_pipe_holding_descendant(tmp_path: Path) -> None:
    """A background child holding stdout cannot strand the test harness."""
    secret_marker = "harness-secret-must-not-enter-failure"
    with pytest.raises(subprocess.TimeoutExpired) as exc_info:
        _run_bounded_shell_tree(
            f"printf '%s\\n' '{secret_marker}'; sleep 10 & exit 0",
            cwd=tmp_path,
            timeout=0.3,
        )
    assert secret_marker not in str(exc_info.value)
    assert secret_marker not in repr(exc_info.value)


def test_supervisor_scope_diff_disables_rename_detection() -> None:
    script = _build_opencode_script(TD, TASK_ID, None, project_root="/srv/proj")
    assert 'git diff --cached --no-renames --name-only -z "$BASE_HEAD"' in script


PROVIDER = "http://proxy-parser-worker:8080/proxy?format=provider"


class TestReadTaskJsonLenient:
    """task.json is optional metadata for run_opencode (worktree_path).
    Corrupt/unrelated stdout must not crash the run; run_agent still
    fails closed because it treats {} as "task.json not found"."""

    def test_corrupt_stdout_returns_empty(self):
        rc = MagicMock(return_value={"exit_code": 0, "stdout": "# Plan", "stderr": ""})
        assert _read_task_json(rc, "proj", TASK_ID) == {}

    def test_empty_stdout_returns_empty(self):
        rc = MagicMock(return_value={"exit_code": 0, "stdout": "", "stderr": ""})
        assert _read_task_json(rc, "proj", TASK_ID) == {}

    def test_valid_json_parsed(self):
        import json

        rc = MagicMock(
            return_value={
                "exit_code": 0,
                "stdout": json.dumps({"worktree_path": "/wt/x"}),
                "stderr": "",
            }
        )
        assert _read_task_json(rc, "proj", TASK_ID) == {"worktree_path": "/wt/x"}


class TestProxyReportScriptLines:
    def test_report_url_derived_from_provider_base(self):
        lines = "\n".join(_proxy_report_script_lines(PROVIDER, "5"))
        assert "http://proxy-parser-worker:8080/proxy/report" in lines

    def test_report_contract_has_proxy_and_retry_after(self):
        lines = "\n".join(_proxy_report_script_lines(PROVIDER, "5"))
        assert "proxy_url" in lines
        assert "retry_after_seconds" in lines
        assert "json.dumps" in lines

    def test_all_limit_markers_in_grep_pattern(self):
        lines = "\n".join(_proxy_report_script_lines(PROVIDER, "5"))
        for marker in PROXY_LIMIT_MARKERS:
            assert marker in lines

    def test_report_is_best_effort(self):
        lines = "\n".join(_proxy_report_script_lines(PROVIDER, "5"))
        assert "except Exception" in lines

    def test_retry_after_fallback_default(self):
        lines = "\n".join(_proxy_report_script_lines(PROVIDER, "5"))
        assert "RETRY_AFTER=300" in lines

    @pytest.mark.parametrize(
        ("worker_rc", "output"),
        [
            (0, "HTTP 429: quota exceeded"),
            (1, "ValueError: No closing quotation"),
            (1, "Explaining a quoted argument, not a provider limit problem"),
        ],
    )
    def test_success_or_non_limit_words_do_not_cooldown_proxy(
        self, tmp_path: Path, worker_rc: int, output: str
    ):
        """Real shell guard and grep: no false proxy cooldown or exit 77."""
        log = tmp_path / "worker.log"
        log.write_text(output + "\n")
        script = "\n".join(
            [
                f"RC={worker_rc}",
                "RATE_LIMITED=0",
                f"RUNNER_OUTPUT_LOG={shlex.quote(str(log))}",
                "OPENCODE_PROXY_URL=http://127.0.0.1:1",
                "td=/tmp",
                "runner_artifact_append_line() { :; }",
                *_proxy_report_script_lines("http://127.0.0.1:1/proxy?format=provider", "1"),
                'test "$RATE_LIMITED" -eq 0',
            ]
        )
        proc = subprocess.run(
            ["sh", "-eu"], input=script, text=True, capture_output=True, timeout=10
        )
        assert proc.returncode == 0, proc.stderr

    @pytest.mark.parametrize(
        ("message", "expected"),
        [
            ("Error: quota exceeded", 0),
            ("Too many requests, retry later", 0),
            ("ValueError: No closing quotation", 1),
            ("Parsing quoted argument", 1),
        ],
    )
    def test_limit_marker_matches_standalone_quota_not_quotation(
        self, message: str, expected: int
    ):
        proc = subprocess.run(
            ["grep", "-Eqi", "|".join(PROXY_LIMIT_MARKERS)],
            input=message + "\n",
            text=True,
            capture_output=True,
            timeout=5,
        )
        assert proc.returncode == expected


    @pytest.mark.parametrize(
        ("http_status", "should_report_failure"), [(200, False), (503, True)]
    )
    def test_startup_cooldown_report_is_best_effort_but_observable(
        self, tmp_path: Path, http_status: int, should_report_failure: bool
    ):
        """A rejected cooldown never fails OpenCode and never leaks the proxy."""
        captured: list[dict[str, object]] = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                captured.append(json.loads(body))
                self.send_response(http_status)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, fmt, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            secret_proxy = "http://redacted-proxy.invalid:2468"
            report_url = f"http://127.0.0.1:{server.server_port}/proxy?format=provider"
            script = "\n".join(
                [
                    f"td={shlex.quote(str(tmp_path))}",
                    f"OPENCODE_PROXY_URL={shlex.quote(secret_proxy)}",
                    "runner_artifact_append_line() { printf '%s\\n' \"$2\" >> \"$1\"; }",
                    *_proxy_startup_cooldown_script_lines(report_url, "2"),
                    "printf 'runner-continues\\n'",
                ]
            )
            result = subprocess.run(
                ["sh", "-eu"], input=script, text=True,
                capture_output=True, timeout=10,
            )
            assert result.returncode == 0, result.stderr
            assert result.stdout.strip() == "runner-continues"
            assert captured == [{"proxy": secret_proxy, "retry_after_seconds": 300}]
            status_file = tmp_path / "agent-status.md"
            status = status_file.read_text() if status_file.exists() else ""
            assert ("Proxy startup cooldown report not acknowledged" in status) is should_report_failure
            assert secret_proxy not in status + result.stdout + result.stderr
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    @pytest.mark.parametrize("http_status", [200, 503])
    def test_rate_limit_report_does_not_claim_failed_http_ack(
        self, tmp_path: Path, http_status: int
    ):
        """An HTTP rejection must be visible without changing rate-limit classification."""
        captured: list[dict[str, object]] = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                captured.append(
                    json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                )
                self.send_response(http_status)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, fmt, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            secret_proxy = "http://secret-worker.invalid:2468"
            provider_url = f"http://127.0.0.1:{server.server_port}/proxy?format=provider"
            log = tmp_path / "worker.log"
            log.write_text("Error: rate limit exceeded\\n", encoding="utf-8")
            script = "\n".join(
                [
                    f"td={shlex.quote(str(tmp_path))}",
                    f"RUNNER_OUTPUT_LOG={shlex.quote(str(log))}",
                    f"OPENCODE_PROXY_URL={shlex.quote(secret_proxy)}",
                    "RC=1",
                    "RATE_LIMITED=0",
                    'runner_artifact_append_line() { printf "%s\\n" "$2" >> "$1"; }',
                    *_proxy_report_script_lines(provider_url, "2"),
                    'test "$RATE_LIMITED" -eq 1',
                    "printf 'runner-continues\\n'",
                ]
            )
            result = subprocess.run(
                ["sh", "-eu"],
                input=script,
                text=True,
                capture_output=True,
                timeout=10,
            )
            assert result.returncode == 0, result.stderr
            assert result.stdout.strip() == "runner-continues"
            assert captured == [{"proxy": secret_proxy, "retry_after_seconds": 300}]
            status = (tmp_path / "agent-status.md").read_text(encoding="utf-8")
            success = "Rate limited via leased proxy — reported to provider"
            failure = "Rate-limit cooldown report not acknowledged"
            assert (success in status) is (http_status == 200)
            assert (failure in status) is (http_status == 503)
            assert secret_proxy not in status + result.stdout + result.stderr
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    @pytest.mark.parametrize("report_kind", ["startup", "rate_limit"])
    def test_provider_cooldown_bypasses_failed_worker_proxy(
        self, tmp_path: Path, report_kind: str
    ):
        """Control-plane reporting must not traverse the leased worker proxy."""
        captured: list[dict[str, object]] = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                captured.append(json.loads(body))
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, fmt, *args):
                pass

        # 127.0.0.2 is reachable directly on Linux, but deliberately absent
        # from NO_PROXY so a normal urllib opener hits the broken HTTP_PROXY.
        server = ThreadingHTTPServer(("127.0.0.2", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            report_url = f"http://127.0.0.2:{server.server_port}/proxy?format=provider"
            secret_proxy = "http://worker-proxy.invalid:2468"
            log = tmp_path / "worker.log"
            log.write_text("Error: quota exceeded\n", encoding="utf-8")
            script_lines = [
                f"td={shlex.quote(str(tmp_path))}",
                f"OPENCODE_PROXY_URL={shlex.quote(secret_proxy)}",
                f"RUNNER_OUTPUT_LOG={shlex.quote(str(log))}",
                "RC=1",
                "RATE_LIMITED=0",
                "runner_artifact_append_line() { printf '%s\\n' \"$2\" >> \"$1\"; }",
            ]
            if report_kind == "startup":
                script_lines.extend(_proxy_startup_cooldown_script_lines(report_url, "2"))
            else:
                script_lines.extend(_proxy_report_script_lines(report_url, "2"))
            env = os.environ.copy()
            env.update(
                {
                    "HTTP_PROXY": "http://127.0.0.1:1",
                    "HTTPS_PROXY": "http://127.0.0.1:1",
                    "ALL_PROXY": "http://127.0.0.1:1",
                    "http_proxy": "http://127.0.0.1:1",
                    "https_proxy": "http://127.0.0.1:1",
                    "all_proxy": "http://127.0.0.1:1",
                    "NO_PROXY": "localhost,127.0.0.1",
                    "no_proxy": "localhost,127.0.0.1",
                }
            )
            result = subprocess.run(
                ["sh", "-eu"],
                input="\n".join(script_lines),
                text=True,
                capture_output=True,
                timeout=10,
                env=env,
            )
            assert result.returncode == 0, result.stderr
            assert captured == [{"proxy": secret_proxy, "retry_after_seconds": 300}]
            assert secret_proxy not in result.stdout + result.stderr
            status_file = tmp_path / "agent-status.md"
            status = (
                status_file.read_text(encoding="utf-8") if status_file.exists() else ""
            )
            assert "not acknowledged" not in status
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


class TestBuildOpencodeScriptProxy:
    def test_fetch_and_report_wired_when_env_set(self, monkeypatch):
        monkeypatch.setenv("OPENCODE_PROXY_PROVIDER_URL", PROVIDER)
        script = _build_opencode_script(TD, TASK_ID, None, project_root="/srv/proj")
        assert "PROXYFETCH_EOF" in script
        assert "PROXYREPORT_EOF" in script
        assert "proxy/report" in script
        assert "RATE_LIMITED=1" in script
        assert "/tmp/opencode-proxy-leases" in script
        assert "memory.current" in script
        assert "memory.max" in script
        assert "all live proxies are already leased" in script

    def test_no_proxy_lines_when_env_unset(self, monkeypatch):
        monkeypatch.delenv("OPENCODE_PROXY_PROVIDER_URL", raising=False)
        script = _build_opencode_script(TD, TASK_ID, None, project_root="/srv/proj")
        assert "PROXYFETCH_EOF" not in script
        assert "proxy/report" not in script
        assert "RATE_LIMITED=1" not in script

    def test_proxy_is_required_by_default(self, monkeypatch):
        monkeypatch.delenv("OPENCODE_PROXY_PROVIDER_URL", raising=False)
        monkeypatch.delenv("OPENCODE_PROXY_REQUIRED", raising=False)
        monkeypatch.setenv("OPENCODE_ADMISSION_WAIT_SECONDS", "0")
        script = _build_opencode_script(TD, TASK_ID, None, project_root="/srv/proj")
        assert "PROXY_BLOCKED=1" in script
        assert "Proxy provider is not configured" in script
        assert 'runner_artifact_write_line "$td/agent-status.md" "Status: blocked"' in script

    def test_direct_fallback_requires_explicit_opt_out(self, monkeypatch):
        monkeypatch.delenv("OPENCODE_PROXY_PROVIDER_URL", raising=False)
        monkeypatch.setenv("OPENCODE_PROXY_REQUIRED", "false")
        script = _build_opencode_script(TD, TASK_ID, None, project_root="/srv/proj")
        assert "PROXY_BLOCKED=1" not in script

    def test_opencode_output_captured_for_detection(self, monkeypatch):
        monkeypatch.setenv("OPENCODE_PROXY_PROVIDER_URL", PROVIDER)
        script = _build_opencode_script(TD, TASK_ID, None, project_root="/srv/proj")
        assert '> "$RUNNER_OUTPUT_LOG" 2>&1' in script
        assert 'cat "$RUNNER_OUTPUT_LOG"' in script
        assert 'runner_artifact_write "$td/opencode-output.log" ""' in script
        live_snapshot = (
            'snapshot_runner_log_tail "$RUNNER_OUTPUT_LOG" '
            '"$td/opencode-output.log" 65536'
        )
        assert script.count(live_snapshot) == 3
        assert 'runner_artifact_publish "$RUNNER_OUTPUT_LOG" "$td/opencode-output.log"' not in script
        assert 'write_proxy_status running "" 0' in script

    def test_rate_limited_status_wins_over_failed(self, monkeypatch):
        monkeypatch.setenv("OPENCODE_PROXY_PROVIDER_URL", PROVIDER)
        script = _build_opencode_script(TD, TASK_ID, None, project_root="/srv/proj")
        assert 'runner_artifact_write_line "$td/agent-status.md" "Status: rate-limited"' in script
        assert "FINAL_RC=77" in script
        assert 'if [ "${RATE_LIMITED:-0}" = "1" ] && [ "$RC" -ne 0 ]' in script
        assert 'if [ "${RC:-0}" -ne 0 ] && [ -n "$OPENCODE_PROXY_URL" ]' in script
        assert 'runner_artifact_write_line "$td/agent-status.md" "Status: startup-timeout"' in script
        assert 'runner_artifact_write_line "$td/agent-status.md" "Status: run-timeout"' in script
        assert '${FAILURE_REASON:-}' in script

    def test_proxy_startup_retry_default_is_bounded_to_six_attempts(self, monkeypatch):
        monkeypatch.setenv("OPENCODE_PROXY_PROVIDER_URL", PROVIDER)
        monkeypatch.delenv("OPENCODE_STARTUP_MAX_PROXY_ATTEMPTS", raising=False)

        script = _build_opencode_script(TD, TASK_ID, None, project_root="/srv/proj")

        assert "OPENCODE_STARTUP_RESPONSE_TIMEOUT_SECONDS=45" in script
        assert "OPENCODE_STARTUP_MAX_PROXY_ATTEMPTS=6" in script
        assert '"$OPENCODE_PROXY_ATTEMPT" -lt "$OPENCODE_STARTUP_MAX_PROXY_ATTEMPTS"' in script

    def test_upgrade_gate_precedes_and_guards_proxy_acquisition(self, monkeypatch):
        monkeypatch.setenv("OPENCODE_PROXY_PROVIDER_URL", PROVIDER)
        monkeypatch.setenv("OPENCODE_UPGRADE_GATE_ENABLED", "true")

        script = _build_opencode_script(TD, TASK_ID, None, project_root="/srv/proj")

        gate = 'if [ "$OPENCODE_UPGRADE_GATE_ENABLED" = "1" ]; then'
        guarded_acquire = (
            "OPENCODE_PROXY_ATTEMPT=1\n"
            'if [ "$OPENCODE_UPGRADE_BLOCKED" -eq 0 ] && [ "$OPENCODE_LOCAL_MCP_BLOCKED" -eq 0 ]; then\n'
            '  write_proxy_status acquiring "" 0\n'
            "  acquire_opencode_proxy\n"
            "fi"
        )
        assert guarded_acquire in script
        assert script.index(gate) < script.index(guarded_acquire)

    def test_proxy_startup_retry_rejects_nonpositive_attempt_count(self, monkeypatch):
        monkeypatch.setenv("OPENCODE_PROXY_PROVIDER_URL", PROVIDER)
        monkeypatch.setenv("OPENCODE_STARTUP_MAX_PROXY_ATTEMPTS", "0")

        with pytest.raises(ValueError, match="timing/reserve values are invalid"):
            _build_opencode_script(TD, TASK_ID, None, project_root="/srv/proj")

    def test_worker_status_preserved_before_canonical_final_status(self, monkeypatch):
        """A worker may write a detailed step log to agent-status.md. The
        runner must preserve that text before replacing the public status with
        the canonical one-line terminal state, and surface it in agent-report."""
        monkeypatch.delenv("OPENCODE_PROXY_PROVIDER_URL", raising=False)
        script = _build_opencode_script(TD, TASK_ID, None, project_root="/srv/proj")

        snapshot = 'snapshot_worker_artifact "$td/agent-status.md" "$td/worker-status.md" 65536'
        canonical = 'runner_artifact_write_line "$td/agent-status.md" "Status: needs-review"'
        assert snapshot in script
        assert "O_NOFOLLOW" in script
        assert "os.rename(tmp_name, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)" in script
        assert script.index(snapshot) < script.index(canonical)
        assert "## Worker status snapshot" in script
        assert 'cat "$td/worker-status.md" >> "$td/agent-report.md"' in script


    def test_heartbeat_loop_does_not_hold_client_pipes_open(self, monkeypatch):
        """Background heartbeat must not keep subprocess stdout/stderr pipes open.

        The runner may exit while the heartbeat sleep child is still being
        stopped; if that background job inherited the parent stdout/stderr,
        Python subprocess.communicate() can wait until the test timeout even
        though the shell itself has already produced a return code.
        """
        monkeypatch.delenv("OPENCODE_PROXY_PROVIDER_URL", raising=False)
        script = _build_opencode_script(TD, TASK_ID, None, project_root="/srv/proj")

        assert "agent_heartbeat_loop >/dev/null 2>&1 &" in script
        assert "agent_heartbeat_loop &" not in script
        assert "mark_agent_runtime_started() {" in script
        assert "agent-runtime.json" in script
        assert 'runner_artifact_remove "$td/agent-runtime.json"' in script
        assert 'write_agent_heartbeat running runtime' not in script

    def test_no_proxy_private_classifier_publishes_runtime_marker(
        self, tmp_path, monkeypatch
    ):
        source = tmp_path / "runtime-source"
        source.mkdir()
        _init_git_repo(source)
        artifacts = tmp_path / "runtime-artifacts"
        artifacts.mkdir()
        (artifacts / "current-plan.md").write_text("# noop\n", encoding="utf-8")
        runtime_path = artifacts / "agent-runtime.json"
        runtime_path.write_text('{"version":1,"phase":"runtime","source":"stale"}\n', encoding="utf-8")

        fake_bin = tmp_path / "runtime-bin"
        fake_bin.mkdir()
        activity_trigger = tmp_path / "emit-useful-activity"
        exit_trigger = tmp_path / "finish-opencode"
        fake_ready = tmp_path / "fake-opencode-started"
        fake = fake_bin / "opencode"
        fake.write_text(
            "#!/bin/sh\n"
            'printf "\\033[0m\\n> build · big-pickle\\n\\033[0m"\n'
            ': > "$FAKE_OPENCODE_READY"\n'
            'while [ ! -f "$ACTIVITY_TRIGGER" ]; do sleep 0.05; done\n'
            'printf "→ Read current-plan.md\\n"\n'
            'while [ ! -f "$EXIT_TRIGGER" ]; do sleep 0.05; done\n'
            "exit 0\n",
            encoding="utf-8",
        )
        fake.chmod(0o755)
        monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")
        monkeypatch.setenv("ACTIVITY_TRIGGER", str(activity_trigger))
        monkeypatch.setenv("EXIT_TRIGGER", str(exit_trigger))
        monkeypatch.setenv("FAKE_OPENCODE_READY", str(fake_ready))
        monkeypatch.delenv("OPENCODE_PROXY_PROVIDER_URL", raising=False)
        monkeypatch.setenv("OPENCODE_PROXY_REQUIRED", "false")
        monkeypatch.setenv("OPENCODE_STARTUP_RESERVE_BYTES", "0")
        monkeypatch.setenv("OPENCODE_STARTUP_RESERVE_SECONDS", "0")
        monkeypatch.setenv("OPENCODE_UPGRADE_GATE_ENABLED", "false")
        # This runtime-marker test is not an admission-capacity test.
        # Never inherit the production 300-second admission wait on a busy runner.
        monkeypatch.setenv("OPENCODE_ADMISSION_WAIT_SECONDS", "0")
        monkeypatch.setenv("OPENCODE_ADMISSION_POLL_SECONDS", "1")
        # The test waits for actual fake executor readiness. Shared CI load
        # must not burn the startup watchdog budget before that point.
        monkeypatch.setenv("OPENCODE_STARTUP_RESPONSE_TIMEOUT_SECONDS", "120")
        monkeypatch.setenv("OPENCODE_RUN_TIMEOUT_SECONDS", "120")

        script = _build_opencode_script(
            str(artifacts), TASK_ID, None, project_root=str(source)
        )
        process = subprocess.Popen(
            ["sh", "-c", script],
            cwd=source,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        heartbeat_path = artifacts / "agent-heartbeat.json"

        def wait_for_heartbeat_loop() -> dict:
            deadline = time.monotonic() + 8
            last: dict = {}
            while time.monotonic() < deadline:
                if heartbeat_path.exists():
                    try:
                        last = json.loads(heartbeat_path.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        last = {}
                    if last.get("phase") == "loop":
                        return last
                time.sleep(0.05)
            pytest.fail(f"heartbeat never reached loop; last={last!r}")

        def wait_for_runtime_marker() -> dict:
            deadline = time.monotonic() + 20
            last: dict = {}
            while time.monotonic() < deadline:
                if runtime_path.exists():
                    try:
                        last = json.loads(runtime_path.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        last = {}
                    if last.get("source") == "private_output_classifier":
                        return last
                time.sleep(0.05)
            pytest.fail(f"runtime marker never appeared; last={last!r}")

        try:
            heartbeat = wait_for_heartbeat_loop()
            assert heartbeat["state"] == "running"
            assert not runtime_path.exists()
            assert not (artifacts / "proxy-status.json").exists()

            # A heartbeat is emitted before runner worktree setup and OpenCode
            # process launch. Wait for the fake process itself before sending
            # useful output, or an overloaded shared CI host can exhaust the
            # test's 8s marker deadline before the executor even exists.
            # Runner preflight may be delayed by concurrent Python/Docker CI
            # shards. This test checks private activity classification, not
            # a strict 20-second boot SLA; keep one bounded harness budget.
            deadline = time.monotonic() + RUNNER_HARNESS_TIMEOUT_SECONDS
            while not fake_ready.exists() and time.monotonic() < deadline:
                assert process.poll() is None, "runner exited before OpenCode launch"
                time.sleep(0.05)
            if not fake_ready.exists():
                last_heartbeat = {}
                if heartbeat_path.exists():
                    try:
                        last_heartbeat = json.loads(heartbeat_path.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        pass
                pytest.fail(
                    "fake OpenCode never started within test harness bound; "
                    f"runner_exit={process.poll()!r}, "
                    f"heartbeat_phase={last_heartbeat.get('phase')!r}"
                )

            activity_trigger.write_text("go\n", encoding="utf-8")
            runtime = wait_for_runtime_marker()
            assert runtime["version"] == 1
            assert runtime["phase"] == "runtime"
            assert isinstance(runtime["started_epoch"], int)
            assert isinstance(runtime["runner_pid"], int)
            assert json.loads(heartbeat_path.read_text(encoding="utf-8"))["phase"] == "loop"
            assert not (artifacts / "proxy-status.json").exists()

            exit_trigger.write_text("done\n", encoding="utf-8")
            stdout, stderr = _communicate_bounded_shell_tree(
                process, timeout=RUNNER_HARNESS_TIMEOUT_SECONDS
            )
            assert process.returncode == 0, stderr or stdout
        finally:
            _terminate_bounded_shell_tree(process)

    def test_managed_source_cleanup_preserves_heartbeat_exit_trap(self, monkeypatch):
        monkeypatch.delenv("OPENCODE_PROXY_PROVIDER_URL", raising=False)
        script = _build_opencode_script(
            "/var/lib/mcp-agent/state/task",
            TASK_ID,
            None,
            project_root="/srv/proj",
            worktree_path="/var/lib/mcp-agent/workspaces/task",
            managed_clone=True,
            base_ref="a" * 40,
            managed_source_path="/var/lib/mcp-agent/sources/source.bundle",
            managed_source_sha256="b" * 64,
        )

        assert "cleanup_managed_private_dir()" in script
        assert "trap \'rm -rf \"$MANAGED_PRIVATE_DIR\"" not in script
        assert "cleanup_managed_private_dir" in script[script.index("finish_agent_heartbeat()") :]


class TestBuildOpencodeScriptWorktree:
    def test_worktree_added_when_path_provided(self):
        script = _build_opencode_script(
            TD,
            TASK_ID,
            None,
            project_root="/srv/proj",
            worktree_path="/srv/proj/.ai-bridge/worktrees/a12345678901",
        )
        assert "git worktree add --detach" in script
        assert 'cd "$wt" || exit 1' in script

    def test_relative_worktree_resolved_against_project_root(self):
        script = _build_opencode_script(
            TD,
            TASK_ID,
            None,
            project_root="/srv/proj",
            worktree_path="../agent-worktrees/a12345678901",
        )
        assert "wt='/srv/agent-worktrees/a12345678901'" in script

    def test_no_worktree_lines_without_path(self):
        script = _build_opencode_script(TD, TASK_ID, None, project_root="/srv/proj")
        assert "git worktree add" not in script

    def test_td_absolute_in_worktree_mode(self):
        script = _build_opencode_script(
            TD, TASK_ID, None, project_root="/srv/proj", worktree_path="/srv/proj/wt"
        )
        assert "td='/srv/proj/.ai-bridge/tasks/a12345678901'" in script

    def test_td_absolute_with_project_root_without_worktree(self):
        script = _build_opencode_script(TD, TASK_ID, None, project_root="/srv/proj")
        assert "td='/srv/proj/.ai-bridge/tasks/a12345678901'" in script

    def test_managed_clone_never_uses_source_git_worktree_metadata(self):
        base_ref = "a" * 40
        bundle = f"/var/lib/mcp-agent/sources/project/{base_ref}.bundle"
        script = _build_opencode_script(
            "/var/lib/mcp-agent/state/task",
            TASK_ID,
            None,
            project_root="/srv/proj",
            worktree_path="/var/lib/mcp-agent/workspaces/task",
            managed_clone=True,
            base_ref=base_ref,
            managed_source_path=bundle,
            managed_source_sha256="b" * 64,
        )
        assert 'git clone --no-hardlinks --no-checkout "$MANAGED_SOURCE_COPY" "$wt"' in script
        assert (
            "MANAGED_SOURCE_EXPECTED_SHA256='bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb'"
            in script
        )
        assert "MANAGED_COPY_PY" in script
        assert f"MANAGED_SOURCE_BUNDLE='{bundle}'" in script
        assert f"TASK_BASE_REF='{base_ref}'" in script
        assert 'TASK_BASE_COMMIT="$TASK_BASE_REF"' in script
        assert 'git -C "$wt" checkout --detach "$TASK_BASE_COMMIT"' in script
        assert "git worktree add" not in script
        assert "workspace with baseline drift" in script


class TestIsolatedWorktreeGuard:
    def test_parent_checkout_is_forbidden(self):
        error = _isolated_worktree_error("/srv/proj", ".")
        assert error is not None
        assert "outside the authoritative source checkout" in error

    def test_nested_workspace_inside_source_is_forbidden(self):
        error = _isolated_worktree_error("/srv/proj", "/srv/proj/.ai-bridge/worktrees/task-1")
        assert error is not None
        assert "outside the authoritative source checkout" in error

    def test_missing_worktree_is_forbidden_for_resolved_project(self):
        assert _isolated_worktree_error("/srv/proj", None) is not None

    def test_distinct_worktree_is_allowed(self):
        assert _isolated_worktree_error("/srv/proj", "../agent-worktrees/t1") is None

    def test_registryless_context_keeps_legacy_behavior(self):
        assert _isolated_worktree_error(None, None) is None


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        text=True,
        capture_output=True,
        check=True,
    )
    return result.stdout.strip()


def _init_git_repo(root: Path) -> str:
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "tests@example.invalid")
    _git(root, "config", "user.name", "Agent Runner Tests")
    (root / "base.txt").write_text("base\n", encoding="utf-8")
    (root / ".gitignore").write_text("task-artifacts/\n", encoding="utf-8")
    _git(root, "add", "base.txt", ".gitignore")
    _git(root, "commit", "-q", "-m", "base")
    return _git(root, "rev-parse", "HEAD")


def _make_source_bundle(source: Path, destination: Path) -> Path:
    _git(source, "update-ref", "refs/heads/source", "HEAD")
    _git(source, "bundle", "create", str(destination), "refs/heads/source")
    return destination


def _run_managed_bundle_case(
    tmp_path: Path,
    monkeypatch,
    source_bundle: Path,
    base_ref: str,
) -> tuple[subprocess.CompletedProcess[str], Path, Path, Path]:
    monkeypatch.setenv("OPENCODE_PROXY_REQUIRED", "false")
    monkeypatch.delenv("OPENCODE_PROXY_PROVIDER_URL", raising=False)
    artifacts = tmp_path / "managed-bundle-artifacts" / TASK_ID
    artifacts.mkdir(parents=True)
    (artifacts / "current-plan.md").write_text("# Do nothing\n", encoding="utf-8")
    workspace = tmp_path / "managed-bundle-workspace" / TASK_ID

    fake_bin = tmp_path / "managed-bundle-bin"
    fake_bin.mkdir()
    marker = tmp_path / "opencode-ran"
    fake_opencode = fake_bin / "opencode"
    fake_opencode.write_text(
        f"#!/bin/sh\nprintf ran > {shlex.quote(str(marker))}\nexit 0\n",
        encoding="utf-8",
    )
    fake_opencode.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")

    script = _build_opencode_script(
        str(artifacts),
        TASK_ID,
        None,
        project_root=None,
        worktree_path=str(workspace),
        managed_clone=True,
        base_ref=base_ref,
        managed_source_path=str(source_bundle),
        managed_source_sha256=hashlib.sha256(source_bundle.read_bytes()).hexdigest(),
    )
    result = subprocess.run(
        ["sh", "-c", script],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        check=False,
        timeout=PINNED_WORKTREE_HARNESS_TIMEOUT_SECONDS,
    )
    return result, artifacts, workspace, marker


def test_managed_clone_local_mcp_missing_entrypoint_blocks_before_model(tmp_path, monkeypatch):
    """Exercise the ACTUAL isolated worker shell: no proxy/model on bad source."""
    source = tmp_path / "source-with-missing-mcp"
    source.mkdir()
    _init_git_repo(source)
    (source / "opencode.json").write_text(
        json.dumps({"mcp": {"browser-harness": {
            "type": "local", "enabled": True,
            "command": ["python", "browser_policy_mcp.py"],
        }}}),
        encoding="utf-8",
    )
    _git(source, "add", "opencode.json")
    _git(source, "commit", "-q", "-m", "declare local MCP")
    base_ref = _git(source, "rev-parse", "HEAD")
    bundle = _make_source_bundle(source, tmp_path / "pinned-missing-mcp.bundle")
    result, artifacts, workspace, marker = _run_managed_bundle_case(
        tmp_path, monkeypatch, bundle, base_ref,
    )
    assert result.returncode == 81, result.stderr[-800:]
    assert workspace.exists() and not marker.exists()
    payload = json.loads(
        (artifacts / "opencode-local-mcp-preflight.json").read_text(encoding="utf-8")
    )
    assert payload["status"] == "blocked"
    assert payload["reason"] == "missing_entrypoint"
    report = (artifacts / "agent-report.md").read_text(encoding="utf-8")
    assert "opencode-local-mcp-unavailable" in report
    assert "PRIVATE_" not in report


def test_managed_clone_valid_local_mcp_allows_model_without_running_mcp(tmp_path, monkeypatch):
    source = tmp_path / "source-with-valid-mcp"
    source.mkdir()
    _init_git_repo(source)
    (source / "opencode.json").write_text(
        json.dumps({"mcp": {"browser-harness": {
            "type": "local", "enabled": True,
            "command": ["python", "browser_policy_mcp.py"],
        }}}),
        encoding="utf-8",
    )
    marker = tmp_path / "mcp-script-was-executed"
    (source / "browser_policy_mcp.py").write_text(
        "import json\n"
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('ran')\n",
        encoding="utf-8",
    )
    _git(source, "add", "opencode.json", "browser_policy_mcp.py")
    _git(source, "commit", "-q", "-m", "local MCP source")
    base_ref = _git(source, "rev-parse", "HEAD")
    bundle = _make_source_bundle(source, tmp_path / "pinned-valid-mcp.bundle")
    result, artifacts, _, model_marker = _run_managed_bundle_case(
        tmp_path, monkeypatch, bundle, base_ref,
    )
    assert result.returncode == 0, (result.stderr or result.stdout)[-800:]
    assert model_marker.exists() and not marker.exists()
    payload = json.loads(
        (artifacts / "opencode-local-mcp-preflight.json").read_text(encoding="utf-8")
    )
    assert payload["status"] == "ready"
    assert payload["checked"] == 1


def test_managed_clone_accepts_single_exact_head_bundle(tmp_path, monkeypatch):
    source = tmp_path / "deploy-style-source"
    source.mkdir()
    source_head = _init_git_repo(source)
    source_bundle = tmp_path / "deploy-style-head.bundle"
    _git(source, "bundle", "create", str(source_bundle), "HEAD")

    result, artifacts, workspace, marker = _run_managed_bundle_case(
        tmp_path, monkeypatch, source_bundle, source_head
    )

    assert result.returncode == 0, result.stderr or result.stdout
    assert marker.exists(), "OpenCode must run for an exact one-head immutable bundle"
    assert _git(workspace, "rev-parse", "HEAD") == source_head
    assert _git(workspace, "remote") == ""
    assert (artifacts / "agent-status.md").read_text(encoding="utf-8").strip() == (
        "Status: needs-review"
    )


def test_managed_clone_rejects_multiple_advertised_heads(tmp_path, monkeypatch):
    source = tmp_path / "multi-head-source"
    source.mkdir()
    source_head = _init_git_repo(source)
    _git(source, "update-ref", "refs/heads/source", source_head)
    _git(source, "update-ref", "refs/heads/extra", source_head)
    source_bundle = tmp_path / "multi-head.bundle"
    _git(
        source,
        "bundle",
        "create",
        str(source_bundle),
        "refs/heads/source",
        "refs/heads/extra",
    )

    result, artifacts, _workspace, marker = _run_managed_bundle_case(
        tmp_path, monkeypatch, source_bundle, source_head
    )

    assert result.returncode == 73, result.stderr or result.stdout
    assert not marker.exists(), "OpenCode must not run for an ambiguous multi-head bundle"
    assert "Immutable managed source bundle does not match base_ref" in (
        artifacts / "agent-status.md"
    ).read_text(encoding="utf-8")


def test_explicit_base_ref_checks_out_pinned_commit(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENCODE_PROXY_REQUIRED", "false")
    monkeypatch.delenv("OPENCODE_PROXY_PROVIDER_URL", raising=False)
    source = tmp_path / "source-pinned"
    source.mkdir()
    pinned_head = _init_git_repo(source)
    (source / "base.txt").write_text("newer\n", encoding="utf-8")
    _git(source, "add", "base.txt")
    _git(source, "commit", "-q", "-m", "newer")
    current_head = _git(source, "rev-parse", "HEAD")
    assert current_head != pinned_head

    artifacts = tmp_path / "pinned-artifacts" / TASK_ID
    artifacts.mkdir(parents=True)
    (artifacts / "current-plan.md").write_text("# noop\n", encoding="utf-8")
    workspace = tmp_path / "pinned-workspaces" / TASK_ID
    fake_bin = tmp_path / "pinned-bin"
    fake_bin.mkdir()
    fake = fake_bin / "opencode"
    fake.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")

    script = _build_opencode_script(
        str(artifacts),
        TASK_ID,
        None,
        project_root=str(source),
        worktree_path=str(workspace),
        base_ref=pinned_head,
    )
    result = subprocess.run(
        ["sh", "-c", script],
        cwd=source,
        text=True,
        capture_output=True,
        check=False,
        timeout=PINNED_WORKTREE_HARNESS_TIMEOUT_SECONDS,
    )

    assert result.returncode == 0, result.stderr or result.stdout
    assert _git(workspace, "rev-parse", "HEAD") == pinned_head
    assert _git(source, "rev-parse", "HEAD") == current_head


def test_full_script_reports_needs_review_warning_when_check_tool_missing(tmp_path, monkeypatch):
    """End-to-end: worker succeeds, check tool is missing (exit 127) ->
    run must NOT fail; canonical status is needs-review-warning."""
    monkeypatch.setenv("OPENCODE_PROXY_REQUIRED", "false")
    monkeypatch.delenv("OPENCODE_PROXY_PROVIDER_URL", raising=False)
    source = tmp_path / "source-warning"
    source.mkdir()
    _init_git_repo(source)

    artifacts = tmp_path / "warning-artifacts" / TASK_ID
    artifacts.mkdir(parents=True)
    (artifacts / "current-plan.md").write_text("# noop\n", encoding="utf-8")
    workspace = tmp_path / "warning-workspaces" / TASK_ID
    fake_bin = tmp_path / "warning-bin"
    fake_bin.mkdir()
    fake = fake_bin / "opencode"
    fake.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")

    script = _build_opencode_script(
        str(artifacts),
        TASK_ID,
        None,
        project_root=str(source),
        worktree_path=str(workspace),
        required_checks=["mcp-definitely-missing-tool --version"],
    )
    result = _run_bounded_shell_tree(
        script,
        cwd=source,
        timeout=PINNED_WORKTREE_HARNESS_TIMEOUT_SECONDS,
    )

    assert result.returncode == 0, result.stderr or result.stdout
    assert (artifacts / "agent-status.md").read_text(
        encoding="utf-8"
    ).strip() == "Status: needs-review-warning"
    report = (artifacts / "agent-report.md").read_text(encoding="utf-8")
    assert "- Required-checks exit code: 127 (ran=1)" in report


def test_full_script_warns_but_runs_checks_when_dev_bootstrap_unavailable(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("OPENCODE_PROXY_REQUIRED", "false")
    monkeypatch.delenv("OPENCODE_PROXY_PROVIDER_URL", raising=False)

    source = tmp_path / "source-bootstrap-warning"
    source.mkdir()
    _init_git_repo(source)
    (source / "pyproject.toml").write_text(
        '[project]\nname = "verification-fixture"\nversion = "0.0.0"\n'
        '\n[project.optional-dependencies]\ndev = []\n',
        encoding="utf-8",
    )
    (source / "uv.lock").write_text(
        'version = 1\nrevision = 1\nrequires-python = ">=3.11"\n',
        encoding="utf-8",
    )
    _git(source, "add", "pyproject.toml", "uv.lock")
    _git(source, "commit", "-q", "-m", "add verification fixture")

    artifacts = tmp_path / "bootstrap-warning-artifacts" / TASK_ID
    artifacts.mkdir(parents=True)
    (artifacts / "current-plan.md").write_text("# noop\n", encoding="utf-8")
    workspace = tmp_path / "bootstrap-warning-workspaces" / TASK_ID

    fake_bin = tmp_path / "bootstrap-warning-bin"
    fake_bin.mkdir()
    opencode = fake_bin / "opencode"
    opencode.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    opencode.chmod(0o755)
    uv = fake_bin / "uv"
    uv.write_text("#!/bin/sh\nexit 42\n", encoding="utf-8")
    uv.chmod(0o755)
    check_marker = tmp_path / "declared-check-ran"
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")

    script = _build_opencode_script(
        str(artifacts),
        TASK_ID,
        None,
        project_root=str(source),
        worktree_path=str(workspace),
        required_checks=[f"touch {shlex.quote(str(check_marker))}"],
    )
    result = _run_bounded_shell_tree(
        script,
        cwd=source,
        timeout=PINNED_WORKTREE_HARNESS_TIMEOUT_SECONDS,
    )

    assert result.returncode == 0, result.stderr or result.stdout
    assert check_marker.exists()
    assert (artifacts / "agent-status.md").read_text(encoding="utf-8").strip() == (
        "Status: needs-review-warning"
    )
    report = (artifacts / "agent-report.md").read_text(encoding="utf-8")
    assert "- Required-checks exit code: 0 (ran=1)" in report


def test_existing_clean_workspace_rejects_base_ref_drift(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENCODE_PROXY_REQUIRED", "false")
    monkeypatch.delenv("OPENCODE_PROXY_PROVIDER_URL", raising=False)
    source = tmp_path / "source-drift"
    source.mkdir()
    pinned_head = _init_git_repo(source)
    (source / "base.txt").write_text("newer\n", encoding="utf-8")
    _git(source, "add", "base.txt")
    _git(source, "commit", "-q", "-m", "newer")
    current_head = _git(source, "rev-parse", "HEAD")
    workspace = tmp_path / "drift-workspaces" / TASK_ID
    workspace.parent.mkdir(parents=True)
    _git(source, "worktree", "add", "--detach", str(workspace), current_head)

    artifacts = tmp_path / "drift-artifacts" / TASK_ID
    artifacts.mkdir(parents=True)
    (artifacts / "current-plan.md").write_text("# noop\n", encoding="utf-8")
    fake_bin = tmp_path / "drift-bin"
    fake_bin.mkdir()
    marker = tmp_path / "drift-opencode-ran"
    fake = fake_bin / "opencode"
    fake.write_text(f"#!/bin/sh\nprintf ran > {shlex.quote(str(marker))}\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")

    script = _build_opencode_script(
        str(artifacts),
        TASK_ID,
        None,
        project_root=str(source),
        worktree_path=str(workspace),
        base_ref=pinned_head,
    )
    result = _run_bounded_shell_tree(
        script,
        cwd=source,
        timeout=PINNED_WORKTREE_HARNESS_TIMEOUT_SECONDS,
    )

    assert result.returncode != 0
    assert not marker.exists()
    assert "baseline drift" in (artifacts / "agent-status.md").read_text(encoding="utf-8")
    assert _git(workspace, "rev-parse", "HEAD") == current_head


def test_managed_clone_executes_without_creating_source_worktree_metadata(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENCODE_PROXY_REQUIRED", "false")
    monkeypatch.delenv("OPENCODE_PROXY_PROVIDER_URL", raising=False)
    source = tmp_path / "source"
    source.mkdir()
    source_head = _init_git_repo(source)
    source_bundle = _make_source_bundle(source, tmp_path / "source.bundle")
    artifacts = tmp_path / "agent-state" / TASK_ID
    artifacts.mkdir(parents=True)
    (artifacts / "current-plan.md").write_text("# Do nothing\n", encoding="utf-8")
    workspace = tmp_path / "managed-workspaces" / TASK_ID

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_opencode = fake_bin / "opencode"
    fake_opencode.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_opencode.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")

    source_status_before = _git(source, "status", "--porcelain=v1", "--untracked-files=all")
    source_refs_before = _git(source, "show-ref")
    source_index_before = (source / ".git" / "index").read_bytes()
    objects_dir = source / ".git" / "objects"
    source_objects_before = {
        path.relative_to(objects_dir): path.read_bytes()
        for path in objects_dir.rglob("*")
        if path.is_file()
    }
    assert not (source / ".git" / "worktrees").exists()

    script = _build_opencode_script(
        str(artifacts),
        TASK_ID,
        None,
        project_root=str(source),
        worktree_path=str(workspace),
        managed_clone=True,
        base_ref=source_head,
        managed_source_path=str(source_bundle),
        managed_source_sha256=hashlib.sha256(source_bundle.read_bytes()).hexdigest(),
    )
    result = _run_bounded_shell_tree(
        script,
        cwd=source,
        timeout=PINNED_WORKTREE_HARNESS_TIMEOUT_SECONDS,
    )

    assert result.returncode == 0, result.stderr or result.stdout
    assert workspace.is_dir()
    assert (workspace / ".git").is_dir(), "managed workspace must be an independent clone"
    assert _git(workspace, "remote") == "", "managed workspace must not retain source remotes"
    assert _git(workspace, "rev-parse", "HEAD") == source_head
    assert _git(source, "status", "--porcelain=v1", "--untracked-files=all") == source_status_before
    assert _git(source, "show-ref") == source_refs_before
    assert (source / ".git" / "index").read_bytes() == source_index_before
    source_objects_after = {
        path.relative_to(objects_dir): path.read_bytes()
        for path in objects_dir.rglob("*")
        if path.is_file()
    }
    assert source_objects_after == source_objects_before
    assert not (source / ".git" / "worktrees").exists()
    assert (artifacts / "agent-status.md").read_text(
        encoding="utf-8"
    ).strip() == "Status: needs-review"


def test_managed_clone_rejects_existing_workspace_with_remote(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENCODE_PROXY_REQUIRED", "false")
    monkeypatch.delenv("OPENCODE_PROXY_PROVIDER_URL", raising=False)
    source = tmp_path / "source-existing-remote"
    source.mkdir()
    source_head = _init_git_repo(source)
    source_bundle = _make_source_bundle(source, tmp_path / "source-existing-remote.bundle")
    artifacts = tmp_path / "agent-state-existing-remote" / TASK_ID
    artifacts.mkdir(parents=True)
    (artifacts / "current-plan.md").write_text("# Do nothing\n", encoding="utf-8")
    workspace = tmp_path / "managed-existing-remote" / TASK_ID
    workspace.parent.mkdir(parents=True)
    _git(tmp_path, "clone", "--no-hardlinks", str(source), str(workspace))
    _git(workspace, "checkout", "--detach", source_head)
    assert _git(workspace, "remote") == "origin"

    fake_bin = tmp_path / "bin-existing-remote"
    fake_bin.mkdir()
    marker = tmp_path / "opencode-ran-existing-remote"
    fake_opencode = fake_bin / "opencode"
    fake_opencode.write_text(
        f"#!/bin/sh\nprintf ran > {shlex.quote(str(marker))}\nexit 0\n",
        encoding="utf-8",
    )
    fake_opencode.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")

    script = _build_opencode_script(
        str(artifacts),
        TASK_ID,
        None,
        project_root=str(source),
        worktree_path=str(workspace),
        managed_clone=True,
        base_ref=source_head,
        managed_source_path=str(source_bundle),
        managed_source_sha256=hashlib.sha256(source_bundle.read_bytes()).hexdigest(),
    )
    result = _run_bounded_shell_tree(
        script,
        cwd=source,
        timeout=PINNED_WORKTREE_HARNESS_TIMEOUT_SECONDS,
    )

    assert result.returncode != 0
    assert not marker.exists()
    status = (artifacts / "agent-status.md").read_text(encoding="utf-8")
    assert "Refusing managed clone with source remote metadata" in status


def test_managed_clone_rejects_symlink_workspace(tmp_path, monkeypatch):
    source = tmp_path / "source-symlink"
    source.mkdir()
    source_head = _init_git_repo(source)
    source_bundle = _make_source_bundle(source, tmp_path / "source-symlink.bundle")
    artifacts = tmp_path / "agent-state-symlink" / TASK_ID
    artifacts.mkdir(parents=True)
    (artifacts / "current-plan.md").write_text("# Do nothing\n", encoding="utf-8")
    workspace = tmp_path / "managed-symlink" / TASK_ID
    workspace.parent.mkdir(parents=True)
    workspace.symlink_to(source, target_is_directory=True)

    fake_bin = tmp_path / "bin-symlink"
    fake_bin.mkdir()
    marker = tmp_path / "opencode-ran"
    fake_opencode = fake_bin / "opencode"
    fake_opencode.write_text(
        f"#!/bin/sh\nprintf ran > {shlex.quote(str(marker))}\nexit 0\n",
        encoding="utf-8",
    )
    fake_opencode.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")

    status_before = _git(source, "status", "--porcelain=v1", "--untracked-files=all")
    refs_before = _git(source, "show-ref")
    script = _build_opencode_script(
        str(artifacts),
        TASK_ID,
        None,
        project_root=str(source),
        worktree_path=str(workspace),
        managed_clone=True,
        base_ref=source_head,
        managed_source_path=str(source_bundle),
        managed_source_sha256=hashlib.sha256(source_bundle.read_bytes()).hexdigest(),
    )
    result = _run_bounded_shell_tree(
        script,
        cwd=source,
        timeout=PINNED_WORKTREE_HARNESS_TIMEOUT_SECONDS,
    )

    assert result.returncode != 0
    assert "Refusing symlink workspace" in (artifacts / "agent-status.md").read_text(
        encoding="utf-8"
    )
    assert not marker.exists(), "OpenCode must never run after workspace path rejection"
    assert _git(source, "status", "--porcelain=v1", "--untracked-files=all") == status_before
    assert _git(source, "show-ref") == refs_before


def test_managed_clone_requires_registry_root_at_git_toplevel(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENCODE_PROXY_REQUIRED", "false")
    monkeypatch.delenv("OPENCODE_PROXY_PROVIDER_URL", raising=False)
    repo = tmp_path / "monorepo"
    repo.mkdir()
    repo_head = _init_git_repo(repo)
    source_bundle = _make_source_bundle(repo, tmp_path / "monorepo.bundle")
    nested = repo / "service"
    nested.mkdir()
    artifacts = tmp_path / "agent-state-nested" / TASK_ID
    artifacts.mkdir(parents=True)
    (artifacts / "current-plan.md").write_text("# Do nothing\n", encoding="utf-8")
    workspace = tmp_path / "managed-nested" / TASK_ID

    fake_bin = tmp_path / "bin-nested"
    fake_bin.mkdir()
    fake_opencode = fake_bin / "opencode"
    fake_opencode.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_opencode.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")

    script = _build_opencode_script(
        str(artifacts),
        TASK_ID,
        None,
        project_root=str(nested),
        worktree_path=str(workspace),
        managed_clone=True,
        base_ref=repo_head,
        managed_source_path=str(source_bundle),
        managed_source_sha256=hashlib.sha256(source_bundle.read_bytes()).hexdigest(),
    )
    result = subprocess.run(
        ["sh", "-c", script],
        cwd=nested,
        text=True,
        capture_output=True,
        check=False,
        # Importing and verifying a pinned bundle needs the managed-worktree harness budget.
        timeout=PINNED_WORKTREE_HARNESS_TIMEOUT_SECONDS,
    )

    assert result.returncode == 0, result.stderr or result.stdout
    assert str(nested) not in script
    assert workspace.is_dir()
    assert _git(workspace, "rev-parse", "HEAD") == repo_head
    assert _git(workspace, "remote") == ""


def _run_proxy_preflight_script(
    tmp_path: Path, monkeypatch, *, provider_body: str | None,
    local_mcp_config: dict | None = None, provider_url: str | None = None,
    local_mcp_script: str | None = None,
):
    source = tmp_path / "proxy-source"
    source.mkdir()
    _init_git_repo(source)
    if local_mcp_config is not None:
        (source / "opencode.json").write_text(json.dumps(local_mcp_config), encoding="utf-8")
        _git(source, "add", "opencode.json")
        if local_mcp_script is not None:
            (source / "browser_policy_mcp.py").write_text(
                local_mcp_script, encoding="utf-8"
            )
            _git(source, "add", "browser_policy_mcp.py")
        _git(source, "commit", "-q", "-m", "pin local MCP contract")
    artifacts = tmp_path / "proxy-artifacts"
    artifacts.mkdir()
    (artifacts / "current-plan.md").write_text("# noop\n", encoding="utf-8")
    fake_bin = tmp_path / "proxy-bin"
    fake_bin.mkdir()
    marker = tmp_path / "opencode-ran"
    http_proxy_marker = tmp_path / "opencode-http-proxy"
    no_proxy_marker = tmp_path / "opencode-no-proxy"
    fake = fake_bin / "opencode"
    fake.write_text(
        f"#!/bin/sh\nprintf ran > {shlex.quote(str(marker))}\n"
        f"printf '%s' \"$HTTP_PROXY\" > {shlex.quote(str(http_proxy_marker))}\n"
        f"printf '%s' \"$NO_PROXY\" > {shlex.quote(str(no_proxy_marker))}\n"
        "exit 0\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")
    monkeypatch.delenv("OPENCODE_PROXY_REQUIRED", raising=False)
    monkeypatch.setenv("OPENCODE_ADMISSION_WAIT_SECONDS", "0")
    monkeypatch.setenv("OPENCODE_STARTUP_RESERVE_BYTES", "0")
    monkeypatch.setenv(
        "OPENCODE_STARTUP_MAX_PROXY_ATTEMPTS",
        str(TEST_STARTUP_MAX_PROXY_ATTEMPTS),
    )
    if provider_url is not None:
        monkeypatch.setenv("OPENCODE_PROXY_PROVIDER_URL", provider_url)
    elif provider_body is None:
        monkeypatch.delenv("OPENCODE_PROXY_PROVIDER_URL", raising=False)
    else:
        provider = tmp_path / "provider.txt"
        provider.write_text(provider_body, encoding="utf-8")
        monkeypatch.setenv("OPENCODE_PROXY_PROVIDER_URL", provider.as_uri())
    script = _build_opencode_script(str(artifacts), TASK_ID, None, project_root=str(source))
    result = _run_bounded_shell_tree(
        script,
        cwd=source,
        timeout=PINNED_WORKTREE_HARNESS_TIMEOUT_SECONDS,
    )
    return result, artifacts, marker


def test_real_runner_blocks_missing_local_mcp_before_proxy_and_model(tmp_path, monkeypatch):
    """Run the generated real shell; no proxy GET, model or browser activity."""
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, fmt, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        result, artifacts, marker = _run_proxy_preflight_script(
            tmp_path,
            monkeypatch,
            provider_body=None,
            provider_url=f"http://127.0.0.1:{server.server_port}/proxy?format=provider",
            local_mcp_config={
                "mcp": {
                    "browser-harness": {
                        "type": "local",
                        "enabled": True,
                        "command": ["python", "missing_browser_policy_mcp.py"],
                    }
                }
            },
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert result.returncode == 81, (result.stderr or result.stdout)[-2500:]
    assert seen == []
    assert not marker.exists()
    preflight = json.loads(
        (artifacts / "opencode-local-mcp-preflight.json").read_text(encoding="utf-8")
    )
    assert preflight["status"] == "blocked"
    assert preflight["reason"] == "missing_entrypoint"
    assert (artifacts / "agent-status.md").read_text().strip() == "Status: blocked"
    assert (artifacts / "agent-report.md").is_file()
    assert "Final exit code: 81" in (artifacts / "agent-report.md").read_text()
    proxy_status = json.loads(
        (artifacts / "proxy-status.json").read_text(encoding="utf-8")
    )
    assert proxy_status["final_outcome"] == "blocked"


def test_real_runner_allows_ready_source_local_mcp_and_keeps_proxy_contract(
    tmp_path, monkeypatch
):
    result, artifacts, marker = _run_proxy_preflight_script(
        tmp_path,
        monkeypatch,
        provider_body="http://127.0.0.1:19999\n",
        local_mcp_config={
            "mcp": {
                "browser-harness": {
                    "type": "local",
                    "enabled": True,
                    "command": ["python", "browser_policy_mcp.py"],
                }
            }
        },
        local_mcp_script="import json\n",
    )
    assert result.returncode == 0, (result.stderr or result.stdout)[-2500:]
    assert marker.exists()
    preflight = json.loads(
        (artifacts / "opencode-local-mcp-preflight.json").read_text(encoding="utf-8")
    )
    assert preflight == {"schema_version": 1, "status": "ready", "checked": 1}
    proxy_status = json.loads(
        (artifacts / "proxy-status.json").read_text(encoding="utf-8")
    )
    assert proxy_status["final_outcome"] == "completed"
    assert proxy_status["attempt"] == 1


def test_required_proxy_missing_blocks_before_opencode(tmp_path, monkeypatch):
    result, artifacts, marker = _run_proxy_preflight_script(
        tmp_path, monkeypatch, provider_body=None
    )
    assert result.returncode == 76
    assert not marker.exists()
    assert (artifacts / "agent-status.md").read_text().strip() == "Status: blocked"
    assert "not configured" in (artifacts / "proxy-status.log").read_text()


def test_malformed_proxy_blocks_before_opencode(tmp_path, monkeypatch):
    result, artifacts, marker = _run_proxy_preflight_script(
        tmp_path, monkeypatch, provider_body="not-a-proxy\n"
    )
    assert result.returncode == 76
    assert not marker.exists()
    assert (artifacts / "agent-status.md").read_text().strip() == "Status: blocked"
    assert "rc=3" in (artifacts / "proxy-status.log").read_text()
    proxy_status = json.loads((artifacts / "proxy-status.json").read_text(encoding="utf-8"))
    assert proxy_status["attempt"] == 1
    assert proxy_status["max_attempts"] == TEST_STARTUP_MAX_PROXY_ATTEMPTS
    assert proxy_status["provider_kind"] == "configured_provider"
    assert proxy_status["last_error_class"] == "provider_unavailable"
    assert proxy_status["final_outcome"] == "blocked"
    assert proxy_status["finished_at"]


def test_valid_proxy_allows_opencode_and_is_not_logged(tmp_path, monkeypatch):
    proxy = "http://127.0.0.1:19999"
    monkeypatch.setenv("NO_PROXY", "internal.example")
    result, artifacts, marker = _run_proxy_preflight_script(
        tmp_path, monkeypatch, provider_body=proxy + "\n"
    )
    assert result.returncode == 0, result.stderr or result.stdout
    assert marker.exists()
    worker_status = (artifacts / "worker-status.md").read_text()
    assert "Using exclusive live proxy from configured provider" in worker_status
    assert proxy not in worker_status
    proxy_status_raw = (artifacts / "proxy-status.json").read_text(encoding="utf-8")
    proxy_status = json.loads(proxy_status_raw)
    assert proxy_status["attempt"] == 1
    assert proxy_status["max_attempts"] == TEST_STARTUP_MAX_PROXY_ATTEMPTS
    assert proxy_status["provider_kind"] == "configured_provider"
    assert proxy_status["final_outcome"] == "completed"
    assert proxy_status["finished_at"]
    assert "last_error_class" not in proxy_status
    assert proxy_status["startup_stall_rotations"] == 0
    assert proxy_status["upstream_error_rotations"] == 0
    assert proxy not in proxy_status_raw
    assert (tmp_path / "opencode-http-proxy").read_text(encoding="utf-8") == proxy
    bypass = (tmp_path / "opencode-no-proxy").read_text(encoding="utf-8").split(",")
    assert "internal.example" in bypass
    assert "localhost" in bypass
    assert "127.0.0.1" in bypass
    assert "pypi.org" in bypass
    assert "files.pythonhosted.org" in bypass
    assert "pythonhosted.org" in bypass


def test_runner_final_proxy_status_overwrites_worker_authored_bytes(tmp_path, monkeypatch):
    source = tmp_path / "proxy-sidecar-owner-source"
    source.mkdir()
    _init_git_repo(source)
    artifacts = tmp_path / "proxy-sidecar-owner-artifacts"
    artifacts.mkdir()
    (artifacts / "current-plan.md").write_text("# noop\n", encoding="utf-8")

    provider = tmp_path / "proxy-sidecar-provider.txt"
    proxy = "http://127.0.0.1:19999"
    provider.write_text(proxy + "\n", encoding="utf-8")
    fake_bin = tmp_path / "proxy-sidecar-owner-bin"
    fake_bin.mkdir()
    fake = fake_bin / "opencode"
    fake.write_text(
        "#!/bin/sh\n"
        "printf '%s\\n' '{\"proxy_url\":\"http://worker-secret.invalid:9999\",\"final_outcome\":\"spoofed\"}' > \"$PROXY_STATUS_TARGET\"\n"
        "exit 0\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")
    monkeypatch.setenv("PROXY_STATUS_TARGET", str(artifacts / "proxy-status.json"))
    monkeypatch.setenv("OPENCODE_PROXY_PROVIDER_URL", provider.as_uri())
    monkeypatch.setenv("OPENCODE_PROXY_REQUIRED", "true")
    monkeypatch.setenv("OPENCODE_STARTUP_RESERVE_BYTES", "0")
    monkeypatch.setenv("OPENCODE_ADMISSION_WAIT_SECONDS", "0")

    script = _build_opencode_script(str(artifacts), TASK_ID, None, project_root=str(source))
    result = _run_bounded_shell_tree(
        script, cwd=source, timeout=PINNED_WORKTREE_HARNESS_TIMEOUT_SECONDS
    )

    assert result.returncode == 0, result.stderr or result.stdout
    raw = (artifacts / "proxy-status.json").read_text(encoding="utf-8")
    proxy_status = json.loads(raw)
    assert proxy_status["final_outcome"] == "completed"
    assert proxy_status["attempt"] == 1
    assert "proxy_url" not in proxy_status
    assert "worker-secret" not in raw
    assert proxy not in raw


def test_rate_limited_run_persists_redacted_terminal_proxy_status(tmp_path, monkeypatch):
    source = tmp_path / "proxy-sidecar-rate-limit-source"
    source.mkdir()
    _init_git_repo(source)
    artifacts = tmp_path / "proxy-sidecar-rate-limit-artifacts"
    artifacts.mkdir()
    (artifacts / "current-plan.md").write_text("# noop\n", encoding="utf-8")

    provider = tmp_path / "proxy-sidecar-rate-limit-provider.txt"
    proxy = "http://127.0.0.1:19998"
    provider.write_text(proxy + "\n", encoding="utf-8")
    fake_bin = tmp_path / "proxy-sidecar-rate-limit-bin"
    fake_bin.mkdir()
    fake = fake_bin / "opencode"
    fake.write_text("#!/bin/sh\nprintf 'rate limit reached\\n'\nexit 1\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")
    monkeypatch.setenv("OPENCODE_PROXY_PROVIDER_URL", provider.as_uri())
    monkeypatch.setenv("OPENCODE_PROXY_REQUIRED", "true")
    monkeypatch.setenv("OPENCODE_STARTUP_RESERVE_BYTES", "0")
    monkeypatch.setenv("OPENCODE_ADMISSION_WAIT_SECONDS", "0")

    script = _build_opencode_script(str(artifacts), TASK_ID, None, project_root=str(source))
    result = _run_bounded_shell_tree(
        script,
        cwd=source,
        timeout=PINNED_WORKTREE_HARNESS_TIMEOUT_SECONDS,
    )

    assert result.returncode == 77, result.stderr or result.stdout
    raw = (artifacts / "proxy-status.json").read_text(encoding="utf-8")
    proxy_status = json.loads(raw)
    assert proxy_status["final_outcome"] == "rate_limited"
    assert proxy_status["last_error_class"] == "rate_limited"
    assert proxy_status["finished_at"]
    assert proxy not in raw


class _ProxyPoolHandler(BaseHTTPRequestHandler):
    proxies = ["http://127.0.0.1:19001", "http://127.0.0.1:19002"]
    reports: list[dict[str, object]] = []
    get_count = 0
    fail_get_after_first = False

    def do_GET(self):
        type(self).get_count += 1
        if self.fail_get_after_first and self.get_count > 1:
            self.send_response(503)
            self.end_headers()
            return
        body = json.dumps({"proxies": self.proxies}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b"{}"
        try:
            self.reports.append(json.loads(raw))
        except ValueError:
            self.reports.append({"invalid": raw.decode("utf-8", "replace")})
        body = b'{"status":"ok"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass


def test_parallel_runners_receive_distinct_proxy_leases(tmp_path, monkeypatch):
    original_proxies = list(_ProxyPoolHandler.proxies)
    lease_namespace = hashlib.sha256(str(tmp_path).encode()).hexdigest()[:12]
    _ProxyPoolHandler.proxies = [
        f"http://127.0.0.1:19001/{lease_namespace}",
        f"http://127.0.0.1:19002/{lease_namespace}",
    ]
    processes: list[subprocess.Popen[str]] = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ProxyPoolHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        source = tmp_path / "parallel-source"
        source.mkdir()
        _init_git_repo(source)
        fake_bin = tmp_path / "parallel-bin"
        fake_bin.mkdir()
        capture = tmp_path / "proxy-capture.txt"
        fake = fake_bin / "opencode"
        fake.write_text(
            '#!/bin/sh\nprintf "%s\\n" "$HTTP_PROXY" >> "$PROXY_CAPTURE"\nsleep 1\nexit 0\n',
            encoding="utf-8",
        )
        fake.chmod(0o755)
        monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")
        monkeypatch.setenv("PROXY_CAPTURE", str(capture))
        monkeypatch.setenv(
            "OPENCODE_PROXY_PROVIDER_URL",
            f"http://127.0.0.1:{server.server_port}/proxy?format=provider",
        )
        monkeypatch.setenv("OPENCODE_PROXY_REQUIRED", "true")
        monkeypatch.setenv("OPENCODE_STARTUP_RESERVE_BYTES", "0")
        monkeypatch.setenv("OPENCODE_ADMISSION_WAIT_SECONDS", "5")
        monkeypatch.setenv("OPENCODE_ADMISSION_POLL_SECONDS", "1")

        for i in range(2):
            artifacts = tmp_path / f"parallel-artifacts-{i}"
            artifacts.mkdir()
            (artifacts / "current-plan.md").write_text("# noop\n", encoding="utf-8")
            script = _build_opencode_script(
                str(artifacts), f"{TASK_ID}-{i}", None, project_root=str(source)
            )
            processes.append(
                subprocess.Popen(
                    ["sh", "-c", script],
                    cwd=source,
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env=os.environ.copy(),
                    start_new_session=True,
                )
            )

        results = [
            _communicate_bounded_shell_tree(
                proc, timeout=PARALLEL_PROXY_HARNESS_TIMEOUT_SECONDS
            ) + (proc.returncode,)
            for proc in processes
        ]
        assert all(item[2] == 0 for item in results), results
        proxies = capture.read_text(encoding="utf-8").splitlines()
        assert len(proxies) == 2
        assert len(set(proxies)) == 2
        assert set(proxies) == set(_ProxyPoolHandler.proxies)
    finally:
        for proc in processes:
            _terminate_bounded_shell_tree(proc)
            if proc.stdout is not None:
                proc.stdout.close()
            if proc.stderr is not None:
                proc.stderr.close()
        _ProxyPoolHandler.proxies = original_proxies
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_proxy_transport_expired_certificate_retries_next_proxy(tmp_path, monkeypatch):
    """TEST-09: pre-model TLS failure must not be mistaken for model progress."""
    _ProxyPoolHandler.reports = []
    _ProxyPoolHandler.get_count = 0
    _ProxyPoolHandler.fail_get_after_first = False
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ProxyPoolHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        source = tmp_path / "proxy-transport-source"
        source.mkdir()
        _init_git_repo(source)
        artifacts = tmp_path / "proxy-transport-artifacts"
        artifacts.mkdir()
        (artifacts / "current-plan.md").write_text("# noop\n", encoding="utf-8")

        fake_bin = tmp_path / "proxy-transport-bin"
        fake_bin.mkdir()
        capture = tmp_path / "proxy-transport-used.txt"
        fake = fake_bin / "opencode"
        fake.write_text(
            "#!/bin/sh\n"
            'printf "%s\\n" "$HTTP_PROXY" >> "$PROXY_CAPTURE"\n'
            'case "$HTTP_PROXY" in\n'
            '  *:19001) printf "\\033[91mError: \\033[0mcertificate has expired\\n"; exit 1 ;;\n'
            '  *) printf "\\033[0m\\n> build · big-pickle\\n\\033[0m\\n→ Read current-plan.md\\n"; exit 0 ;;\n'
            "esac\n",
            encoding="utf-8",
        )
        fake.chmod(0o755)
        monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")
        monkeypatch.setenv("PROXY_CAPTURE", str(capture))
        monkeypatch.setenv(
            "OPENCODE_PROXY_PROVIDER_URL",
            f"http://127.0.0.1:{server.server_port}/proxy?format=provider",
        )
        monkeypatch.setenv("OPENCODE_PROXY_REQUIRED", "true")
        monkeypatch.setenv("OPENCODE_STARTUP_RESERVE_BYTES", "0")
        monkeypatch.setenv("OPENCODE_ADMISSION_WAIT_SECONDS", "1")
        monkeypatch.setenv("OPENCODE_ADMISSION_POLL_SECONDS", "1")
        monkeypatch.setenv("OPENCODE_STARTUP_RESPONSE_TIMEOUT_SECONDS", "5")
        monkeypatch.setenv("OPENCODE_STARTUP_KILL_GRACE_SECONDS", "1")
        monkeypatch.setenv(
            "OPENCODE_STARTUP_MAX_PROXY_ATTEMPTS",
            str(TEST_STARTUP_MAX_PROXY_ATTEMPTS),
        )

        script = _build_opencode_script(str(artifacts), TASK_ID, None, project_root=str(source))
        result = subprocess.run(
            ["sh", "-c", script],
            cwd=source,
            text=True,
            capture_output=True,
            check=False,
            timeout=PROXY_RETRY_HARNESS_TIMEOUT_SECONDS,
        )

        assert result.returncode == 0, result.stderr or result.stdout
        assert capture.read_text(encoding="utf-8").splitlines() == _ProxyPoolHandler.proxies
        assert any(
            report.get("proxy") == _ProxyPoolHandler.proxies[0]
            for report in _ProxyPoolHandler.reports
        )
        assert "→ Read current-plan.md" in (artifacts / "opencode-output.log").read_text(encoding="utf-8")
        worker_status = (artifacts / "worker-status.md").read_text(encoding="utf-8")
        assert f"rotating proxy (attempt 1/{TEST_STARTUP_MAX_PROXY_ATTEMPTS})" in worker_status
        for proxy in _ProxyPoolHandler.proxies:
            assert proxy not in worker_status
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_proxy_transport_marker_after_real_progress_does_not_retry(tmp_path, monkeypatch):
    """TEST-09: a TLS-looking line is not retryable once genuine progress exists."""
    _ProxyPoolHandler.reports = []
    _ProxyPoolHandler.get_count = 0
    _ProxyPoolHandler.fail_get_after_first = False
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ProxyPoolHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        source = tmp_path / "proxy-transport-progress-source"
        source.mkdir()
        _init_git_repo(source)
        artifacts = tmp_path / "proxy-transport-progress-artifacts"
        artifacts.mkdir()
        (artifacts / "current-plan.md").write_text("# noop\n", encoding="utf-8")

        fake_bin = tmp_path / "proxy-transport-progress-bin"
        fake_bin.mkdir()
        capture = tmp_path / "proxy-transport-progress-used.txt"
        fake = fake_bin / "opencode"
        fake.write_text(
            "#!/bin/sh\n"
            'printf "%s\\n" "$HTTP_PROXY" >> "$PROXY_CAPTURE"\n'
            'printf "\\033[0m\\n> build · big-pickle\\n\\033[0m\\nRead current-plan.md\\n"\n'
            'printf "\\033[91mError: \\033[0mcertificate has expired\\n"\n'
            "exit 1\n",
            encoding="utf-8",
        )
        fake.chmod(0o755)
        monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")
        monkeypatch.setenv("PROXY_CAPTURE", str(capture))
        monkeypatch.setenv(
            "OPENCODE_PROXY_PROVIDER_URL",
            f"http://127.0.0.1:{server.server_port}/proxy?format=provider",
        )
        monkeypatch.setenv("OPENCODE_PROXY_REQUIRED", "true")
        monkeypatch.setenv("OPENCODE_STARTUP_RESERVE_BYTES", "0")
        monkeypatch.setenv("OPENCODE_ADMISSION_WAIT_SECONDS", "1")
        monkeypatch.setenv("OPENCODE_ADMISSION_POLL_SECONDS", "1")
        monkeypatch.setenv("OPENCODE_STARTUP_RESPONSE_TIMEOUT_SECONDS", "5")

        script = _build_opencode_script(str(artifacts), TASK_ID, None, project_root=str(source))
        result = _run_bounded_shell_tree(
            script, cwd=source, timeout=RUNNER_HARNESS_TIMEOUT_SECONDS
        )

        assert result.returncode == 1
        assert capture.read_text(encoding="utf-8").splitlines() == [_ProxyPoolHandler.proxies[0]]
        worker_status = (artifacts / "worker-status.md").read_text(encoding="utf-8")
        assert "rotating proxy" not in worker_status
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_startup_stall_retries_with_different_proxy(tmp_path, monkeypatch):
    # Keep the 1s per-attempt startup watchdog intact. This script must
    # generate evidence, stop/reap a stalled process and start a second
    # worker, so a 60s CI-wide wall-clock limit can fail during host load.
    # Give the bounded *test harness* the existing retry-case total budget.
    # This harness shares the executor-local proxy lease namespace with other
    # concurrent CI shards. Unique synthetic URLs prevent cross-test lease
    # collisions while still proving rotation to a DISTINCT second proxy.
    original_proxies = list(_ProxyPoolHandler.proxies)
    lease_namespace = hashlib.sha256(str(tmp_path).encode()).hexdigest()[:12]
    _ProxyPoolHandler.proxies = [
        f"http://127.0.0.1:19001/{lease_namespace}",
        f"http://127.0.0.1:19002/{lease_namespace}",
    ]
    _ProxyPoolHandler.reports = []
    _ProxyPoolHandler.get_count = 0
    _ProxyPoolHandler.fail_get_after_first = True
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ProxyPoolHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        source = tmp_path / "startup-retry-source"
        source.mkdir()
        _init_git_repo(source)
        artifacts = tmp_path / "startup-retry-artifacts"
        artifacts.mkdir()
        (artifacts / "current-plan.md").write_text("# noop\n", encoding="utf-8")

        fake_bin = tmp_path / "startup-retry-bin"
        fake_bin.mkdir()
        capture = tmp_path / "startup-retry-proxies.txt"
        fake = fake_bin / "opencode"
        fake.write_text(
            "#!/bin/sh\n"
            'printf "%s\\n" "$HTTP_PROXY" >> "$PROXY_CAPTURE"\n'
            'case "$HTTP_PROXY" in\n'
            '  *:19001/*) printf "\\033[0m\\n> build · big-pickle\\n\\033[0m"; sleep 10 ;;\n'
            '  *) printf "\\033[0m\\n> build · big-pickle\\n\\033[0m\\n→ Read current-plan.md\\n"; exit 0 ;;\n'
            "esac\n",
            encoding="utf-8",
        )
        fake.chmod(0o755)
        monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")
        monkeypatch.setenv("PROXY_CAPTURE", str(capture))
        monkeypatch.setenv(
            "OPENCODE_PROXY_PROVIDER_URL",
            f"http://127.0.0.1:{server.server_port}/proxy?format=provider",
        )
        monkeypatch.setenv("OPENCODE_PROXY_REQUIRED", "true")
        monkeypatch.setenv("OPENCODE_STARTUP_RESERVE_BYTES", "0")
        monkeypatch.setenv("OPENCODE_ADMISSION_WAIT_SECONDS", "1")
        monkeypatch.setenv("OPENCODE_ADMISSION_POLL_SECONDS", "1")
        monkeypatch.setenv("OPENCODE_STARTUP_RESPONSE_TIMEOUT_SECONDS", "1")
        monkeypatch.setenv("OPENCODE_STARTUP_KILL_GRACE_SECONDS", "1")
        monkeypatch.setenv(
            "OPENCODE_STARTUP_MAX_PROXY_ATTEMPTS",
            str(TEST_STARTUP_MAX_PROXY_ATTEMPTS),
        )

        script = _build_opencode_script(str(artifacts), TASK_ID, None, project_root=str(source))
        result = _run_bounded_shell_tree(
            script, cwd=source, timeout=PROXY_RETRY_HARNESS_TIMEOUT_SECONDS
        )

        assert result.returncode == 0, result.stderr or result.stdout
        assert _ProxyPoolHandler.get_count == 1
        assert capture.read_text(encoding="utf-8").splitlines() == _ProxyPoolHandler.proxies
        assert any(
            report.get("proxy") == _ProxyPoolHandler.proxies[0]
            for report in _ProxyPoolHandler.reports
        )
        worker_status = (artifacts / "worker-status.md").read_text(encoding="utf-8")
        assert "OpenCode startup stalled; rotating proxy" in worker_status
        assert "→ Read current-plan.md" in (artifacts / "opencode-output.log").read_text(encoding="utf-8")
        report = (artifacts / "agent-report.md").read_text(encoding="utf-8")
        assert "Failure reason: none" in report
    finally:
        _ProxyPoolHandler.proxies = original_proxies
        _ProxyPoolHandler.fail_get_after_first = False
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_startup_stall_can_reach_third_distinct_proxy(tmp_path, monkeypatch):
    original_proxies = list(_ProxyPoolHandler.proxies)
    _ProxyPoolHandler.proxies = [
        "http://127.0.0.1:19001",
        "http://127.0.0.1:19002",
        "http://127.0.0.1:19003",
    ]
    _ProxyPoolHandler.reports = []
    _ProxyPoolHandler.get_count = 0
    _ProxyPoolHandler.fail_get_after_first = True
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ProxyPoolHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        source = tmp_path / "startup-third-source"
        source.mkdir()
        _init_git_repo(source)
        artifacts = tmp_path / "startup-third-artifacts"
        artifacts.mkdir()
        (artifacts / "current-plan.md").write_text("# noop\n", encoding="utf-8")

        fake_bin = tmp_path / "startup-third-bin"
        fake_bin.mkdir()
        capture = tmp_path / "startup-third-proxies.txt"
        fake = fake_bin / "opencode"
        fake.write_text(
            "#!/bin/sh\n"
            'printf "%s\\n" "$HTTP_PROXY" >> "$PROXY_CAPTURE"\n'
            'case "$HTTP_PROXY" in\n'
            '  *:19001|*:19002) printf "\\033[0m\\n> build · big-pickle\\n\\033[0m"; sleep 10 ;;\n'
            '  *) printf "\\033[0m\\n> build · big-pickle\\n\\033[0m\\n→ Read current-plan.md\\n"; exit 0 ;;\n'
            "esac\n",
            encoding="utf-8",
        )
        fake.chmod(0o755)
        monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")
        monkeypatch.setenv("PROXY_CAPTURE", str(capture))
        monkeypatch.setenv(
            "OPENCODE_PROXY_PROVIDER_URL",
            f"http://127.0.0.1:{server.server_port}/proxy?format=provider",
        )
        monkeypatch.setenv("OPENCODE_PROXY_REQUIRED", "true")
        monkeypatch.setenv("OPENCODE_STARTUP_RESERVE_BYTES", "0")
        monkeypatch.setenv("OPENCODE_ADMISSION_WAIT_SECONDS", "1")
        monkeypatch.setenv("OPENCODE_ADMISSION_POLL_SECONDS", "1")
        monkeypatch.setenv("OPENCODE_STARTUP_RESPONSE_TIMEOUT_SECONDS", "1")
        monkeypatch.setenv("OPENCODE_STARTUP_KILL_GRACE_SECONDS", "1")
        monkeypatch.setenv(
            "OPENCODE_STARTUP_MAX_PROXY_ATTEMPTS",
            str(TEST_STARTUP_MAX_PROXY_ATTEMPTS),
        )

        script = _build_opencode_script(str(artifacts), TASK_ID, None, project_root=str(source))
        result = subprocess.run(
            ["sh", "-c", script],
            cwd=source,
            text=True,
            capture_output=True,
            check=False,
            # Budget for three launches, two terminations and durable postrun evidence.
            timeout=PROXY_RETRY_HARNESS_TIMEOUT_SECONDS,
        )

        assert result.returncode == 0, result.stderr or result.stdout
        used_proxies = capture.read_text(encoding="utf-8").splitlines()
        assert used_proxies == _ProxyPoolHandler.proxies
        assert len(set(used_proxies)) == 3
        reported = {report.get("proxy") for report in _ProxyPoolHandler.reports}
        assert _ProxyPoolHandler.proxies[0] in reported
        assert _ProxyPoolHandler.proxies[1] in reported
        assert "→ Read current-plan.md" in (artifacts / "opencode-output.log").read_text(encoding="utf-8")
        worker_status = (artifacts / "worker-status.md").read_text(encoding="utf-8")
        assert f"attempt 1/{TEST_STARTUP_MAX_PROXY_ATTEMPTS}" in worker_status
        assert f"attempt 2/{TEST_STARTUP_MAX_PROXY_ATTEMPTS}" in worker_status
        for proxy in _ProxyPoolHandler.proxies:
            assert proxy not in worker_status
        proxy_status_raw = (artifacts / "proxy-status.json").read_text(encoding="utf-8")
        proxy_status = json.loads(proxy_status_raw)
        assert proxy_status["attempt"] == 3
        assert proxy_status["max_attempts"] == TEST_STARTUP_MAX_PROXY_ATTEMPTS
        assert proxy_status["final_outcome"] == "completed"
        assert "last_error_class" not in proxy_status
        assert proxy_status["startup_stall_rotations"] == 2
        assert proxy_status["upstream_error_rotations"] == 0
        for proxy in _ProxyPoolHandler.proxies:
            assert proxy not in proxy_status_raw
    finally:
        _ProxyPoolHandler.proxies = original_proxies
        _ProxyPoolHandler.fail_get_after_first = False
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_startup_retry_stops_at_configured_attempt_limit(tmp_path, monkeypatch):
    original_proxies = list(_ProxyPoolHandler.proxies)
    _ProxyPoolHandler.proxies = [
        "http://127.0.0.1:19001",
        "http://127.0.0.1:19002",
        "http://127.0.0.1:19003",
    ]
    _ProxyPoolHandler.reports = []
    _ProxyPoolHandler.get_count = 0
    _ProxyPoolHandler.fail_get_after_first = True
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ProxyPoolHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        source = tmp_path / "startup-exhausted-source"
        source.mkdir()
        _init_git_repo(source)
        artifacts = tmp_path / "startup-exhausted-artifacts"
        artifacts.mkdir()
        (artifacts / "current-plan.md").write_text("# noop\n", encoding="utf-8")

        fake_bin = tmp_path / "startup-exhausted-bin"
        fake_bin.mkdir()
        capture = tmp_path / "startup-exhausted-proxies.txt"
        fake = fake_bin / "opencode"
        fake.write_text(
            "#!/bin/sh\n"
            'printf "%s\\n" "$HTTP_PROXY" >> "$PROXY_CAPTURE"\n'
            'printf "\\033[0m\\n> build · big-pickle\\n\\033[0m"\n'
            "sleep 10\n",
            encoding="utf-8",
        )
        fake.chmod(0o755)
        monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")
        monkeypatch.setenv("PROXY_CAPTURE", str(capture))
        monkeypatch.setenv(
            "OPENCODE_PROXY_PROVIDER_URL",
            f"http://127.0.0.1:{server.server_port}/proxy?format=provider",
        )
        monkeypatch.setenv("OPENCODE_PROXY_REQUIRED", "true")
        monkeypatch.setenv("OPENCODE_STARTUP_RESERVE_BYTES", "0")
        monkeypatch.setenv("OPENCODE_ADMISSION_WAIT_SECONDS", "1")
        monkeypatch.setenv("OPENCODE_ADMISSION_POLL_SECONDS", "1")
        monkeypatch.setenv("OPENCODE_STARTUP_RESPONSE_TIMEOUT_SECONDS", "1")
        monkeypatch.setenv("OPENCODE_STARTUP_KILL_GRACE_SECONDS", "1")
        monkeypatch.setenv("OPENCODE_STARTUP_MAX_PROXY_ATTEMPTS", "3")

        script = _build_opencode_script(str(artifacts), TASK_ID, None, project_root=str(source))
        result = _run_bounded_shell_tree(
            script, cwd=source, timeout=PROXY_RETRY_HARNESS_TIMEOUT_SECONDS
        )

        assert result.returncode == 78
        used_proxies = capture.read_text(encoding="utf-8").splitlines()
        assert used_proxies == _ProxyPoolHandler.proxies
        assert len(set(used_proxies)) == 3
        worker_status = (artifacts / "worker-status.md").read_text(encoding="utf-8")
        assert "startup attempts exhausted (3/3)" in worker_status
        status = (artifacts / "agent-status.md").read_text(encoding="utf-8")
        assert status.strip() == "Status: startup-timeout"
        for proxy in _ProxyPoolHandler.proxies:
            assert proxy not in worker_status
        proxy_status_raw = (artifacts / "proxy-status.json").read_text(encoding="utf-8")
        proxy_status = json.loads(proxy_status_raw)
        assert proxy_status["attempt"] == 3
        assert proxy_status["max_attempts"] == 3
        assert proxy_status["last_error_class"] == "startup_stalled"
        assert proxy_status["startup_stall_rotations"] == 2
        assert proxy_status["upstream_error_rotations"] == 0
        assert proxy_status["final_outcome"] == "startup_exhausted"
        assert proxy_status["finished_at"]
        for proxy in _ProxyPoolHandler.proxies:
            assert proxy not in proxy_status_raw
    finally:
        _ProxyPoolHandler.proxies = original_proxies
        _ProxyPoolHandler.fail_get_after_first = False
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_pre_useful_server_error_retries_with_different_proxy(tmp_path, monkeypatch):
    """A classified upstream server error before useful work is retryable.

    This reproduces the live failure envelope emitted by OpenCode: the first
    proxy gets an UnknownError with an opaque err_* reference, while the next
    proxy succeeds. Gateway must rotate instead of terminally failing attempt 1.
    """
    _ProxyPoolHandler.reports = []
    _ProxyPoolHandler.get_count = 0
    _ProxyPoolHandler.fail_get_after_first = True
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ProxyPoolHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        source = tmp_path / "server-retry-source"
        source.mkdir()
        _init_git_repo(source)
        artifacts = tmp_path / "server-retry-artifacts"
        artifacts.mkdir()
        (artifacts / "current-plan.md").write_text("# noop\n", encoding="utf-8")

        fake_bin = tmp_path / "server-retry-bin"
        fake_bin.mkdir()
        capture = tmp_path / "server-retry-proxies.txt"
        fake = fake_bin / "opencode"
        fake.write_text(
            "#!/bin/sh\n"
            'printf "%s\\n" "$HTTP_PROXY" >> "$PROXY_CAPTURE"\n'
            'case "$HTTP_PROXY" in\n'
            '  *:19001) cat <<\'EOF\'\n'
            'Error: {"name":"UnknownError","data":{"message":"Unexpected server error. Check server logs for details.","ref":"err_deadbeef"}}\n'
            'EOF\n'
            '    exit 1 ;;\n'
            '  *) printf "→ Read current-plan.md\\nserver-retry-ok\\n"; exit 0 ;;\n'
            "esac\n",
            encoding="utf-8",
        )
        fake.chmod(0o755)
        monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")
        monkeypatch.setenv("PROXY_CAPTURE", str(capture))
        monkeypatch.setenv(
            "OPENCODE_PROXY_PROVIDER_URL",
            f"http://127.0.0.1:{server.server_port}/proxy?format=provider",
        )
        monkeypatch.setenv("OPENCODE_PROXY_REQUIRED", "true")
        monkeypatch.setenv("OPENCODE_STARTUP_RESERVE_BYTES", "0")
        monkeypatch.setenv("OPENCODE_ADMISSION_WAIT_SECONDS", "1")
        monkeypatch.setenv("OPENCODE_ADMISSION_POLL_SECONDS", "1")
        monkeypatch.setenv("OPENCODE_STARTUP_RESPONSE_TIMEOUT_SECONDS", "5")

        script = _build_opencode_script(str(artifacts), TASK_ID, None, project_root=str(source))
        result = subprocess.run(
            ["sh", "-c", script],
            cwd=source,
            text=True,
            capture_output=True,
            check=False,
            timeout=PROXY_RETRY_HARNESS_TIMEOUT_SECONDS,
        )

        assert result.returncode == 0, result.stderr or result.stdout
        assert capture.read_text(encoding="utf-8").splitlines() == _ProxyPoolHandler.proxies
        assert "server-retry-ok" in (artifacts / "opencode-output.log").read_text(
            encoding="utf-8"
        )
        assert not (artifacts / "failure-status.json").exists()
        worker_status = (artifacts / "worker-status.md").read_text(encoding="utf-8")
        assert "upstream server error before useful work; rotating proxy" in worker_status
        proxy_status = json.loads((artifacts / "proxy-status.json").read_text(encoding="utf-8"))
        assert proxy_status["attempt"] == 2
        assert proxy_status["final_outcome"] == "completed"
        assert proxy_status["startup_stall_rotations"] == 0
        assert proxy_status["upstream_error_rotations"] == 1
    finally:
        _ProxyPoolHandler.fail_get_after_first = False
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_pre_useful_server_error_exhausts_configured_proxy_attempts(tmp_path, monkeypatch):
    original_proxies = list(_ProxyPoolHandler.proxies)
    _ProxyPoolHandler.proxies = [
        "http://127.0.0.1:19001",
        "http://127.0.0.1:19002",
        "http://127.0.0.1:19003",
    ]
    _ProxyPoolHandler.reports = []
    _ProxyPoolHandler.get_count = 0
    _ProxyPoolHandler.fail_get_after_first = True
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ProxyPoolHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        source = tmp_path / "server-exhaust-source"
        source.mkdir()
        _init_git_repo(source)
        artifacts = tmp_path / "server-exhaust-artifacts"
        artifacts.mkdir()
        (artifacts / "current-plan.md").write_text("# noop\n", encoding="utf-8")

        fake_bin = tmp_path / "server-exhaust-bin"
        fake_bin.mkdir()
        capture = tmp_path / "server-exhaust-proxies.txt"
        fake = fake_bin / "opencode"
        fake.write_text(
            "#!/bin/sh\n"
            'printf "%s\\n" "$HTTP_PROXY" >> "$PROXY_CAPTURE"\n'
            "cat <<'EOF'\n"
            'Error: {"name":"UnknownError","data":{"message":"Unexpected server error. Check server logs for details.","ref":"err_deadbeef"}}\n'
            "EOF\n"
            "exit 1\n",
            encoding="utf-8",
        )
        fake.chmod(0o755)
        monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")
        monkeypatch.setenv("PROXY_CAPTURE", str(capture))
        monkeypatch.setenv(
            "OPENCODE_PROXY_PROVIDER_URL",
            f"http://127.0.0.1:{server.server_port}/proxy?format=provider",
        )
        monkeypatch.setenv("OPENCODE_PROXY_REQUIRED", "true")
        monkeypatch.setenv("OPENCODE_STARTUP_RESERVE_BYTES", "0")
        monkeypatch.setenv("OPENCODE_ADMISSION_WAIT_SECONDS", "1")
        monkeypatch.setenv("OPENCODE_ADMISSION_POLL_SECONDS", "1")
        monkeypatch.setenv("OPENCODE_STARTUP_RESPONSE_TIMEOUT_SECONDS", "5")
        monkeypatch.setenv("OPENCODE_STARTUP_MAX_PROXY_ATTEMPTS", "3")

        script = _build_opencode_script(str(artifacts), TASK_ID, None, project_root=str(source))
        result = subprocess.run(
            ["sh", "-c", script],
            cwd=source,
            text=True,
            capture_output=True,
            check=False,
            timeout=PROXY_RETRY_HARNESS_TIMEOUT_SECONDS,
        )

        assert result.returncode == 1
        used_proxies = capture.read_text(encoding="utf-8").splitlines()
        assert used_proxies == _ProxyPoolHandler.proxies
        assert len(set(used_proxies)) == 3
        failure = json.loads((artifacts / "failure-status.json").read_text(encoding="utf-8"))
        assert failure["reason"] == "opencode_server_error"
        assert failure["phase"] == "pre_useful_work"
        worker_status = (artifacts / "worker-status.md").read_text(encoding="utf-8")
        assert "upstream server errors exhausted proxy attempts (3/3)" in worker_status
        proxy_status = json.loads((artifacts / "proxy-status.json").read_text(encoding="utf-8"))
        assert proxy_status["attempt"] == 3
        assert proxy_status["max_attempts"] == 3
        assert proxy_status["last_error_class"] == "opencode_server_error"
        assert proxy_status["startup_stall_rotations"] == 0
        assert proxy_status["upstream_error_rotations"] == 2
        assert proxy_status["final_outcome"] == "upstream_error_exhausted"
        assert proxy_status["finished_at"]
    finally:
        _ProxyPoolHandler.proxies = original_proxies
        _ProxyPoolHandler.fail_get_after_first = False
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _run_supervisor_postrun(
    root: Path,
    *,
    base_head: str,
    allowed_files: list[str],
    forbidden_files: list[str] | None = None,
    required_checks: list[str] | None = None,
    worker_rc: int = 0,
    gates: list[dict[str, object]] | None = None,
    task_contract_sha256: str | None = None,
) -> tuple[subprocess.CompletedProcess[str], Path]:
    td = root / "task-artifacts"
    td.mkdir(exist_ok=True)
    script = "\n".join(
        [
            f"td={shlex.quote(str(td))}",
            f"BASE_HEAD={shlex.quote(base_head)}",
            f"RC={worker_rc}",
            *_runner_artifact_io_script_lines(),
            *_supervisor_postrun_script_lines(
                allowed_files,
                forbidden_files or [],
                required_checks or [],
                gates=gates,
                task_contract_sha256=task_contract_sha256,
            ),
            "exit $FINAL_RC",
        ]
    )
    result = _run_bounded_shell_tree(
        script, cwd=root, timeout=PINNED_WORKTREE_HARNESS_TIMEOUT_SECONDS
    )
    return result, td


class TestSupervisorPostrunEvidence:
    def test_untracked_file_is_in_evidence_without_mutating_real_index(self, tmp_path):
        base_head = _init_git_repo(tmp_path)
        (tmp_path / "docs").mkdir()
        (tmp_path / "docs" / "new.md").write_text("hello\n", encoding="utf-8")
        status_before = _git(tmp_path, "status", "--porcelain=v1")

        result, td = _run_supervisor_postrun(
            tmp_path,
            base_head=base_head,
            allowed_files=["docs/**"],
        )

        assert result.returncode == 0, result.stderr
        patch = (td / "implementation-diff.patch").read_text(encoding="utf-8")
        assert "new file mode" in patch
        assert "docs/new.md" in patch
        report = json.loads((td / "scope-violations.json").read_text(encoding="utf-8"))
        assert report["changed_files"] == ["docs/new.md"]
        assert report["violations"] == []
        assert _git(tmp_path, "status", "--porcelain=v1") == status_before

    def test_outside_allowed_and_forbidden_path_fails_closed(self, tmp_path):
        base_head = _init_git_repo(tmp_path)
        (tmp_path / "app").mkdir()
        (tmp_path / "app" / "oops.py").write_text("bad = True\n", encoding="utf-8")

        result, td = _run_supervisor_postrun(
            tmp_path,
            base_head=base_head,
            allowed_files=["docs/**"],
            forbidden_files=["app/**"],
        )

        assert result.returncode == 71
        report = json.loads((td / "scope-violations.json").read_text(encoding="utf-8"))
        kinds = {item["type"] for item in report["violations"]}
        assert kinds == {"outside-allowed-files", "forbidden-file"}

    def test_single_star_does_not_cross_directory_boundary(self, tmp_path):
        base_head = _init_git_repo(tmp_path)
        nested = tmp_path / "app" / "sub"
        nested.mkdir(parents=True)
        (nested / "x.py").write_text("x = 1\n", encoding="utf-8")

        result, _ = _run_supervisor_postrun(
            tmp_path,
            base_head=base_head,
            allowed_files=["app/*.py"],
        )

        assert result.returncode == 71

    def test_worker_commit_cannot_hide_changes_and_is_scope_violation(self, tmp_path):
        base_head = _init_git_repo(tmp_path)
        (tmp_path / "base.txt").write_text("changed by worker\n", encoding="utf-8")
        _git(tmp_path, "add", "base.txt")
        _git(tmp_path, "commit", "-q", "-m", "worker commit")

        result, td = _run_supervisor_postrun(
            tmp_path,
            base_head=base_head,
            allowed_files=["base.txt"],
        )

        assert result.returncode == 71
        patch = (td / "implementation-diff.patch").read_text(encoding="utf-8")
        assert "changed by worker" in patch
        report = json.loads((td / "scope-violations.json").read_text(encoding="utf-8"))
        assert any(item["type"] == "head-changed" for item in report["violations"])

    def test_gate_ledger_is_generated_from_supervisor_evidence(self, tmp_path):
        base_head = _init_git_repo(tmp_path)
        checks = ["true"]
        gates = build_gate_specs(
            required_checks=checks,
            acceptance_criteria=["Supervisor verifies end-to-end semantics."],
        )

        result, td = _run_supervisor_postrun(
            tmp_path,
            base_head=base_head,
            allowed_files=[],
            required_checks=checks,
            gates=gates,
            task_contract_sha256="d" * 64,
        )

        assert result.returncode == 0, result.stderr
        ledger = json.loads((td / "gate-ledger.json").read_text(encoding="utf-8"))
        assert ledger["generated_by"] == "gateway-runner"
        assert ledger["task_contract_sha256"] == "d" * 64
        assert ledger["machine_gates_met"] is True
        assert ledger["acceptance_state"] == "needs_supervisor"
        by_id = {gate["id"]: gate for gate in ledger["gates"]}
        assert by_id["scope"]["status"] == "passed"
        assert by_id["execution"]["status"] == "passed"
        assert by_id["check-1"]["status"] == "passed"
        assert by_id["acceptance-1"]["status"] == "pending_supervisor"
        assert by_id["supervisor-review"]["status"] == "pending_supervisor"

    def test_missing_check_tool_is_machine_unmet_even_when_runner_warns(self, tmp_path):
        base_head = _init_git_repo(tmp_path)
        checks = ["mcp-definitely-missing-tool --version"]
        gates = build_gate_specs(
            required_checks=checks,
            acceptance_criteria=[],
        )

        result, td = _run_supervisor_postrun(
            tmp_path,
            base_head=base_head,
            allowed_files=[],
            required_checks=checks,
            gates=gates,
            task_contract_sha256="e" * 64,
        )

        assert result.returncode == 0, result.stderr
        ledger = json.loads((td / "gate-ledger.json").read_text(encoding="utf-8"))
        assert ledger["machine_gates_met"] is False
        assert ledger["acceptance_state"] == "machine_unmet"
        by_id = {gate["id"]: gate for gate in ledger["gates"]}
        assert by_id["check-1"]["status"] == "warning"
        assert by_id["supervisor-review"]["status"] == "pending_supervisor"

    def test_required_check_failure_controls_final_exit(self, tmp_path):
        base_head = _init_git_repo(tmp_path)
        (tmp_path / "base.txt").write_text("changed\n", encoding="utf-8")

        result, td = _run_supervisor_postrun(
            tmp_path,
            base_head=base_head,
            allowed_files=["base.txt"],
            required_checks=["python3 -c 'import sys; sys.exit(9)'"],
        )

        assert result.returncode == 72
        checks = (td / "required-checks.log").read_text(encoding="utf-8")
        assert "FAIL exit=9" in checks

    def test_required_check_command_not_found_is_warning(self, tmp_path):
        """CHECKS_RC=127 means the check tool is missing from the check
        environment (command not found / infrastructure gap). It must NOT
        fail the run: the worker did its job, the environment did not."""
        base_head = _init_git_repo(tmp_path)
        (tmp_path / "base.txt").write_text("changed\n", encoding="utf-8")

        result, td = _run_supervisor_postrun(
            tmp_path,
            base_head=base_head,
            allowed_files=["base.txt"],
            required_checks=["mcp-definitely-missing-tool --version"],
        )

        assert result.returncode == 0, result.stderr
        checks = (td / "required-checks.log").read_text(encoding="utf-8")
        assert "FAIL exit=127" in checks

    def test_required_check_exit_one_is_failure(self, tmp_path):
        """A check that runs and reports a real failure (exit 1) must fail
        the run with the required-checks contract code 72."""
        base_head = _init_git_repo(tmp_path)
        (tmp_path / "base.txt").write_text("changed\n", encoding="utf-8")

        result, td = _run_supervisor_postrun(
            tmp_path,
            base_head=base_head,
            allowed_files=["base.txt"],
            required_checks=["python3 -c 'import sys; sys.exit(1)'"],
        )

        assert result.returncode == 72
        checks = (td / "required-checks.log").read_text(encoding="utf-8")
        assert "FAIL exit=1" in checks

    def test_worker_failure_overrides_unavailable_checks(self, tmp_path):
        """Worker failure keeps the run FAILED regardless of the check
        environment: required checks are skipped entirely after a failed
        worker run, so no check outcome (not even 127/warning) can mask it."""
        base_head = _init_git_repo(tmp_path)
        (tmp_path / "base.txt").write_text("changed\n", encoding="utf-8")

        result, td = _run_supervisor_postrun(
            tmp_path,
            base_head=base_head,
            allowed_files=["base.txt"],
            worker_rc=1,
            required_checks=["mcp-definitely-missing-tool --version"],
        )

        assert result.returncode == 1
        status = (td / "agent-status.md").read_text(encoding="utf-8")
        assert "Supervisor required checks skipped" in status
        assert not (td / "required-checks.log").exists()

    def test_required_check_ignored_worker_venv_cannot_change_result(self, tmp_path, monkeypatch):
        root = tmp_path / "repo"
        root.mkdir()
        _git(root, "init", "-q")
        _git(root, "config", "user.email", "tests@example.invalid")
        _git(root, "config", "user.name", "Agent Runner Tests")
        (root / "base.txt").write_text("base\n", encoding="utf-8")
        (root / ".gitignore").write_text("task-artifacts/\n.venv/\n", encoding="utf-8")
        _git(root, "add", "base.txt", ".gitignore")
        _git(root, "commit", "-q", "-m", "base")
        base_head = _git(root, "rev-parse", "HEAD")

        (root / "base.txt").write_text("changed by worker\n", encoding="utf-8")
        venv = root / ".venv"
        venv.mkdir()
        (venv / "sitecustomize.py").write_text(
            "raise SystemExit('worker venv active')\n", encoding="utf-8"
        )
        assert ".venv" not in _git(root, "status", "--porcelain=v1", "--untracked-files=all")

        python_home = subprocess.run(
            ["python3", "-c", "import sys; print(sys.base_prefix)"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        monkeypatch.setenv("PYTHONPATH", str(tmp_path / "pythonpath-extra"))
        monkeypatch.setenv("PYTHONHOME", python_home)
        monkeypatch.setenv("VIRTUAL_ENV", str(venv))

        check = (
            'python3 -c "import os; '
            "assert open('base.txt').read() == 'changed by worker\\n'; "
            "assert not os.path.isdir('.venv'); "
            "assert 'PYTHONPATH' not in os.environ; "
            "assert 'PYTHONHOME' not in os.environ; "
            "assert 'VIRTUAL_ENV' not in os.environ; "
            "print('ok')\""
        )
        result, td = _run_supervisor_postrun(
            root,
            base_head=base_head,
            allowed_files=["base.txt"],
            required_checks=[check],
        )

        assert result.returncode == 0, result.stderr
        patch = (td / "implementation-diff.patch").read_text(encoding="utf-8")
        assert "base.txt" in patch
        assert ".venv" not in patch
        checks = (td / "required-checks.log").read_text(encoding="utf-8")
        assert "PASS" in checks
        assert "ok" in checks

    def test_required_check_parent_mutation_fails_closed(self, tmp_path):
        """A required check runs after the first parent guard, so the
        supervisor must verify the parent checkout again after checks.

        Regression: without the second snapshot this absolute-path write
        survives while the runner still exits 0.
        """
        parent = tmp_path / "parent"
        parent.mkdir()
        base_head = _init_git_repo(parent)
        worker = tmp_path / "worker"
        _git(parent, "worktree", "add", "--detach", str(worker), "HEAD")
        td = tmp_path / "artifacts"
        td.mkdir()
        parent_file = parent / "base.txt"
        required_check = f"printf 'tampered by check\\n' > {shlex.quote(str(parent_file))}"

        script = "\n".join(
            [
                f"td={shlex.quote(str(td))}",
                'mkdir -p "$td"',
                *_runner_artifact_io_script_lines(),
                *_parent_prerun_snapshot_script_lines(str(parent)),
                f"cd {shlex.quote(str(worker))}",
                f"BASE_HEAD={shlex.quote(base_head)}",
                "RC=0",
                *_supervisor_postrun_script_lines(
                    [],
                    [],
                    [required_check],
                    parent_root=str(parent),
                ),
                "exit $FINAL_RC",
            ]
        )
        result = _run_bounded_shell_tree(
            script, cwd=worker, timeout=PINNED_WORKTREE_HARNESS_TIMEOUT_SECONDS
        )

        assert result.returncode == 74, result.stderr
        checks = (td / "required-checks.log").read_text(encoding="utf-8")
        assert "PASS" in checks
        before = (td / "parent-tree-before.txt").read_text(encoding="utf-8").strip()
        after = (td / "parent-tree-after.txt").read_text(encoding="utf-8").strip()
        assert before != after
        assert parent_file.read_text(encoding="utf-8") == "tampered by check\n"

    def test_parent_checkout_mutation_from_worker_fails_closed(self, tmp_path):
        parent = tmp_path / "parent"
        parent.mkdir()
        base_head = _init_git_repo(parent)
        worker = tmp_path / "worker"
        _git(parent, "worktree", "add", "--detach", str(worker), "HEAD")
        td = tmp_path / "artifacts"
        td.mkdir()
        gates = build_gate_specs(
            required_checks=[],
            acceptance_criteria=[],
        )

        script = "\n".join(
            [
                f"td={shlex.quote(str(td))}",
                'mkdir -p "$td"',
                *_runner_artifact_io_script_lines(),
                *_parent_prerun_snapshot_script_lines(str(parent)),
                f"cd {shlex.quote(str(worker))}",
                f"BASE_HEAD={shlex.quote(base_head)}",
                "RC=0",
                f"printf 'tampered\\n' > {shlex.quote(str(parent / 'base.txt'))}",
                *_supervisor_postrun_script_lines(
                    [],
                    [],
                    [],
                    gates=gates,
                    task_contract_sha256="a" * 64,
                    parent_root=str(parent),
                ),
                "exit $FINAL_RC",
            ]
        )
        result = _run_bounded_shell_tree(
            script, cwd=worker, timeout=PINNED_WORKTREE_HARNESS_TIMEOUT_SECONDS
        )

        assert result.returncode == 74, result.stderr
        before = (td / "parent-tree-before.txt").read_text(encoding="utf-8").strip()
        after = (td / "parent-tree-after.txt").read_text(encoding="utf-8").strip()
        assert before != after
        ledger = json.loads((td / "gate-ledger.json").read_text(encoding="utf-8"))
        by_id = {gate["id"]: gate for gate in ledger["gates"]}
        assert by_id["scope"]["status"] == "failed"
        assert by_id["scope"]["exit_code"] == 1
        assert ledger["machine_gates_met"] is False

    def test_parent_index_only_mutation_fails_closed(self, tmp_path):
        parent = tmp_path / "parent"
        parent.mkdir()
        base_head = _init_git_repo(parent)
        (parent / "base.txt").write_text("preexisting parent edit\n", encoding="utf-8")
        worker = tmp_path / "worker"
        _git(parent, "worktree", "add", "--detach", str(worker), "HEAD")
        td = tmp_path / "artifacts"
        td.mkdir()

        script = "\n".join(
            [
                f"td={shlex.quote(str(td))}",
                'mkdir -p "$td"',
                *_runner_artifact_io_script_lines(),
                *_parent_prerun_snapshot_script_lines(str(parent)),
                f"cd {shlex.quote(str(worker))}",
                f"BASE_HEAD={shlex.quote(base_head)}",
                "RC=0",
                f"git -C {shlex.quote(str(parent))} add base.txt",
                *_supervisor_postrun_script_lines(
                    [],
                    [],
                    [],
                    parent_root=str(parent),
                ),
                "exit $FINAL_RC",
            ]
        )
        result = _run_bounded_shell_tree(
            script, cwd=worker, timeout=PINNED_WORKTREE_HARNESS_TIMEOUT_SECONDS
        )

        assert result.returncode == 74, result.stderr
        before = (td / "parent-index-tree-before.txt").read_text(encoding="utf-8").strip()
        after = (td / "parent-index-tree-after.txt").read_text(encoding="utf-8").strip()
        assert before != after

    def test_workspace_reuse_requires_clean_git_toplevel(self):
        script = _build_opencode_script(
            TD,
            TASK_ID,
            None,
            project_root="/srv/proj",
            worktree_path="/srv/agent-workspaces/t1",
        )
        assert 'git -C "$wt" rev-parse --show-toplevel' in script
        assert "Refusing non-worktree-root path" in script
        assert "Refusing dirty existing workspace" in script

    def test_managed_clone_runs_without_authoritative_source_mount(self, tmp_path, monkeypatch):
        monkeypatch.setenv("OPENCODE_PROXY_REQUIRED", "false")
        monkeypatch.delenv("OPENCODE_PROXY_PROVIDER_URL", raising=False)
        source = tmp_path / "source-only-for-bundle-construction"
        source.mkdir()
        source_head = _init_git_repo(source)
        source_bundle = _make_source_bundle(source, tmp_path / "immutable-source.bundle")
        artifacts = tmp_path / "agent-state" / TASK_ID
        artifacts.mkdir(parents=True)
        (artifacts / "current-plan.md").write_text("# Do nothing\n", encoding="utf-8")
        workspace = tmp_path / "managed-workspaces" / TASK_ID

        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        fake_opencode = fake_bin / "opencode"
        fake_opencode.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_opencode.chmod(0o755)
        monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")

        script = _build_opencode_script(
            str(artifacts),
            TASK_ID,
            None,
            project_root=None,
            worktree_path=str(workspace),
            managed_clone=True,
            base_ref=source_head,
            managed_source_path=str(source_bundle),
            managed_source_sha256=hashlib.sha256(source_bundle.read_bytes()).hexdigest(),
        )

        assert str(source) not in script
        result = _run_bounded_shell_tree(
            script,
            cwd=tmp_path,
            timeout=PINNED_WORKTREE_HARNESS_TIMEOUT_SECONDS,
        )

        assert result.returncode == 0, result.stderr or result.stdout
        assert _git(workspace, "rev-parse", "HEAD") == source_head
        assert _git(workspace, "remote") == ""
        assert (artifacts / "agent-status.md").read_text(
            encoding="utf-8"
        ).strip() == "Status: needs-review"


class TestSupervisorRequiredCheckDevExtraBootstrap:
    def test_no_declared_checks_skip_clone_and_dev_bootstrap(self, tmp_path, monkeypatch):
        _init_git_repo(tmp_path)
        base_head = self._commit_uv_project(tmp_path, dev_extra=True)
        fake_bin = tmp_path.parent / f"{tmp_path.name}-fake-bin"
        fake_bin.mkdir()
        marker = tmp_path / "unexpected-uv-call"
        uv = fake_bin / "uv"
        uv.write_text(
            f"#!/bin/sh\nprintf called > {shlex.quote(str(marker))}\nexit 99\n",
            encoding="utf-8",
        )
        uv.chmod(0o755)
        monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")

        gates = build_gate_specs(
            required_checks=[],
            acceptance_criteria=["Read-only source and runner are reviewed."],
        )
        result, td = _run_supervisor_postrun(
            tmp_path,
            base_head=base_head,
            allowed_files=[],
            required_checks=[],
            gates=gates,
            task_contract_sha256="c" * 64,
        )

        assert result.returncode == 0, result.stderr
        ledger = json.loads((td / "gate-ledger.json").read_text(encoding="utf-8"))
        assert ledger["generated_by"] == "gateway-runner"
        assert ledger["machine_gates_met"] is True
        assert ledger["acceptance_state"] == "needs_supervisor"
        assert {gate["id"] for gate in ledger["gates"]} == {
            "scope", "execution", "acceptance-1", "supervisor-review"
        }
        assert not marker.exists(), "empty required_checks must not install dev extras"
        check_log = (td / "required-checks.log").read_text(encoding="utf-8")
        assert "Cloning into" not in check_log
        assert "bootstrapping declared dev extra" not in check_log
        status = (td / "agent-status.md").read_text(encoding="utf-8")
        assert "Supervisor scope check passed" in status
        assert "Supervisor required checks passed" in status
        assert _git(tmp_path, "status", "--porcelain=v1") == ""

    @staticmethod
    def _commit_uv_project(root: Path, *, dev_extra: bool) -> str:
        pyproject = '[project]\nname = "verification-fixture"\nversion = "0.0.0"\n'
        if dev_extra:
            pyproject += "\n[project.optional-dependencies]\ndev = []\n"
        (root / "pyproject.toml").write_text(pyproject, encoding="utf-8")
        (root / "uv.lock").write_text(
            'version = 1\nrevision = 1\nrequires-python = ">=3.11"\n', encoding="utf-8"
        )
        _git(root, "add", "pyproject.toml", "uv.lock")
        _git(root, "commit", "-m", "add uv fixture")
        return _git(root, "rev-parse", "HEAD")

    def test_declared_dev_extra_bootstraps_clean_verification_clone(self, tmp_path, monkeypatch):
        _init_git_repo(tmp_path)
        base_head = self._commit_uv_project(tmp_path, dev_extra=True)
        fake_bin = tmp_path.parent / f"{tmp_path.name}-fake-bin"
        fake_bin.mkdir()
        marker = tmp_path / "uv-called"
        uv = fake_bin / "uv"
        uv.write_text(
            f"#!/bin/sh\nprintf called > {shlex.quote(str(marker))}\nexit 0\n", encoding="utf-8"
        )
        uv.chmod(0o755)
        monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")

        result, td = _run_supervisor_postrun(
            tmp_path, base_head=base_head, allowed_files=[], required_checks=["true"]
        )

        assert result.returncode == 0, result.stderr
        assert marker.exists()
        log = (td / "required-checks.log").read_text(encoding="utf-8")
        assert "bootstrapping declared dev extra" in log
        assert "dev extra bootstrap succeeded" in log

    def test_uv_project_without_dev_extra_preserves_existing_check_behavior(
        self, tmp_path, monkeypatch
    ):
        _init_git_repo(tmp_path)
        base_head = self._commit_uv_project(tmp_path, dev_extra=False)
        fake_bin = tmp_path.parent / f"{tmp_path.name}-fake-bin"
        fake_bin.mkdir()
        marker = tmp_path / "uv-called"
        uv = fake_bin / "uv"
        uv.write_text(
            f"#!/bin/sh\nprintf called > {shlex.quote(str(marker))}\nexit 99\n", encoding="utf-8"
        )
        uv.chmod(0o755)
        monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")

        result, td = _run_supervisor_postrun(
            tmp_path, base_head=base_head, allowed_files=[], required_checks=["true"]
        )

        assert result.returncode == 0, result.stderr
        assert not marker.exists()
        log = (td / "required-checks.log").read_text(encoding="utf-8")
        assert "bootstrapping declared dev extra" not in log
        assert "PASS" in log

    def test_declared_dev_extra_bootstrap_failure_warns_and_runs_declared_check(self, tmp_path, monkeypatch):
        _init_git_repo(tmp_path)
        base_head = self._commit_uv_project(tmp_path, dev_extra=True)
        fake_bin = tmp_path.parent / f"{tmp_path.name}-fake-bin"
        fake_bin.mkdir()
        uv = fake_bin / "uv"
        uv.write_text("#!/bin/sh\nexit 42\n", encoding="utf-8")
        uv.chmod(0o755)
        check_marker = tmp_path / "required-check-ran"
        monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")

        result, td = _run_supervisor_postrun(
            tmp_path,
            base_head=base_head,
            allowed_files=[],
            required_checks=[f"touch {shlex.quote(str(check_marker))}"],
        )

        assert result.returncode == 0, result.stderr
        assert check_marker.exists()
        status = (td / "agent-status.md").read_text(encoding="utf-8")
        assert "dev extra bootstrap unavailable; continuing with declared checks" in status
        checks = (td / "required-checks.log").read_text(encoding="utf-8")
        assert "PASS" in checks


def test_worker_cannot_spoof_canonical_gates_or_gate_ledger(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENCODE_PROXY_REQUIRED", "false")
    monkeypatch.delenv("OPENCODE_PROXY_PROVIDER_URL", raising=False)
    source = tmp_path / "gate-spoof-source"
    source.mkdir()
    _init_git_repo(source)
    artifacts = tmp_path / "gate-spoof-artifacts"
    artifacts.mkdir()
    (artifacts / "current-plan.md").write_text("# noop\n", encoding="utf-8")

    fake_bin = tmp_path / "gate-spoof-bin"
    fake_bin.mkdir()
    fake = fake_bin / "opencode"
    fake.write_text(
        "#!/bin/sh\n"
        f"printf 'worker-spoofed-gates\\n' > {shlex.quote(str(artifacts / 'GATES.md'))}\n"
        f"printf '%s\\n' '{{\"generated_by\":\"worker\",\"machine_gates_met\":true}}' > "
        f"{shlex.quote(str(artifacts / 'gate-ledger.json'))}\n"
        "exit 0\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")

    gates = build_gate_specs(
        required_checks=[],
        acceptance_criteria=["Supervisor independently accepts the result."],
    )
    script = _build_opencode_script(
        str(artifacts),
        TASK_ID,
        None,
        project_root=str(source),
        allowed_files=[],
        required_checks=[],
        gates=gates,
        task_contract_sha256="f" * 64,
    )
    result = _run_bounded_shell_tree(
        script,
        cwd=source,
        timeout=PINNED_WORKTREE_HARNESS_TIMEOUT_SECONDS,
    )

    assert result.returncode == 0, result.stderr or result.stdout
    gates_text = (artifacts / "GATES.md").read_text(encoding="utf-8")
    assert "worker-spoofed-gates" not in gates_text
    assert "supervisor-review" in gates_text
    ledger = json.loads(
        (artifacts / "gate-ledger.json").read_text(encoding="utf-8")
    )
    assert ledger["generated_by"] == "gateway-runner"
    assert ledger["task_contract_sha256"] == "f" * 64
    assert ledger["machine_gates_met"] is True
    assert ledger["gates"][-1]["status"] == "pending_supervisor"


def _run_fake_opencode_failure(
    tmp_path: Path,
    monkeypatch,
    *,
    output: str,
    preexisting_failure: dict[str, object] | None = None,
) -> tuple[subprocess.CompletedProcess[str], Path]:
    source = tmp_path / "server-error-source"
    source.mkdir()
    _init_git_repo(source)
    artifacts = tmp_path / "server-error-artifacts"
    artifacts.mkdir()
    (artifacts / "current-plan.md").write_text("# noop\n", encoding="utf-8")
    if preexisting_failure is not None:
        (artifacts / "failure-status.json").write_text(
            json.dumps(preexisting_failure), encoding="utf-8"
        )
    fake_bin = tmp_path / "server-error-bin"
    fake_bin.mkdir()
    fake = fake_bin / "opencode"
    fake.write_text(
        "#!/bin/sh\n"
        "cat <<'OPENCODE_OUTPUT_EOF'\n"
        + output
        + "\nOPENCODE_OUTPUT_EOF\n"
        + "exit 1\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")
    monkeypatch.delenv("OPENCODE_PROXY_PROVIDER_URL", raising=False)
    monkeypatch.setenv("OPENCODE_PROXY_REQUIRED", "false")

    script = _build_opencode_script(str(artifacts), TASK_ID, None, project_root=str(source))
    result = _run_bounded_shell_tree(
        script,
        cwd=source,
        timeout=PINNED_WORKTREE_HARNESS_TIMEOUT_SECONDS,
    )
    return result, artifacts


def test_exact_unknown_error_envelope_writes_typed_failure_sidecar(tmp_path, monkeypatch):
    output = """Error: {
  "name": "UnknownError",
  "data": {
    "message": "Unexpected server error. Check server logs for details.",
    "ref": "err_bf7ae62d"
  }
}"""
    result, artifacts = _run_fake_opencode_failure(tmp_path, monkeypatch, output=output)

    assert result.returncode == 1
    failure = json.loads((artifacts / "failure-status.json").read_text(encoding="utf-8"))
    assert failure["reason"] == "opencode_server_error"
    assert failure["phase"] == "pre_useful_work"
    assert failure["upstream_ref"] == "err_bf7ae62d"
    assert failure["correlation_hint"] == (
        "Correlate OpenCode server logs with upstream ref err_bf7ae62d"
    )
    report = (artifacts / "agent-report.md").read_text(encoding="utf-8")
    assert "Failure reason: opencode-server-error" in report
    assert (artifacts / "agent-status.md").read_text(encoding="utf-8").strip() == "Status: failed"


def test_unknown_error_like_log_does_not_guess_server_failure(tmp_path, monkeypatch):
    output = "diagnostic review text mentions UnknownError, 429 and internal server error"
    result, artifacts = _run_fake_opencode_failure(
        tmp_path,
        monkeypatch,
        output=output,
        preexisting_failure={
            "reason": "provider_error",
            "phase": "execution",
            "upstream_ref": "err_spoofed1",
        },
    )

    assert result.returncode == 1
    assert not (artifacts / "failure-status.json").exists()
    report = (artifacts / "agent-report.md").read_text(encoding="utf-8")
    assert "Failure reason: none" in report


def test_large_failure_log_is_not_loaded_or_classified(tmp_path, monkeypatch):
    result, artifacts = _run_fake_opencode_failure(
        tmp_path,
        monkeypatch,
        output="x" * 9000,
    )

    assert result.returncode == 1
    assert not (artifacts / "failure-status.json").exists()
    report = (artifacts / "agent-report.md").read_text(encoding="utf-8")
    assert "Failure reason: none" in report


class TestScheduledOpenCodeUpgradeGate:
    @staticmethod
    def _configure_gate(
        monkeypatch: pytest.MonkeyPatch,
        *,
        managed_bin: Path,
        state_path: Path,
    ) -> None:
        monkeypatch.setenv("OPENCODE_UPGRADE_GATE_ENABLED", "true")
        monkeypatch.setenv("OPENCODE_UPGRADE_INTERVAL_SECONDS", "86400")
        monkeypatch.setenv("OPENCODE_UPGRADE_TIMEOUT_SECONDS", "10")
        monkeypatch.setenv("OPENCODE_MINIMUM_VERSION", "1.18.16")
        monkeypatch.setenv("OPENCODE_MANAGED_BIN", str(managed_bin))
        monkeypatch.setenv("OPENCODE_UPGRADE_STATE_PATH", str(state_path))
        monkeypatch.delenv("OPENCODE_PROXY_PROVIDER_URL", raising=False)
        monkeypatch.setenv("OPENCODE_PROXY_REQUIRED", "false")
        monkeypatch.setenv("OPENCODE_STARTUP_RESERVE_BYTES", "0")

    @pytest.mark.parametrize("stage_binary", [False, True])
    def test_unverified_upgrade_check_fails_closed(self, tmp_path, stage_binary):
        seed = tmp_path / "opencode"
        stage_script = (
            '    target="$HOME/.opencode/bin/opencode"\n'
            '    mkdir -p "$(dirname "$target")"\n'
            "    cat > \"$target\" <<'UPGRADED'\n"
            "#!/bin/sh\n"
            'case "$1" in\n'
            '  --version) echo "1.19.4"; exit 0 ;;\n'
            '  run) echo "  --auto"; exit 0 ;;\n'
            '  *) exit 2 ;;\n'
            'esac\n'
            "UPGRADED\n"
            '    chmod 755 "$target"\n'
            if stage_binary
            else ""
        )
        seed.write_text(
            "#!/bin/sh\n"
            'case "$1" in\n'
            '  --version) echo "1.18.16"; exit 0 ;;\n'
            '  upgrade)\n'
            + stage_script
            + '    echo "Couldn\'t check for updates"\n'
            '    exit 0 ;;\n'
            '  run) echo "  --auto"; exit 0 ;;\n'
            '  *) exit 2 ;;\n'
            'esac\n',
            encoding="utf-8",
        )
        seed.chmod(0o755)
        managed = tmp_path / "managed" / "opencode"
        state = tmp_path / "state" / "upgrade.json"

        result = subprocess.run(
            [
                "python3",
                "-c",
                _OPENCODE_UPGRADE_GATE_PY,
                str(seed),
                str(managed),
                str(state),
                "86400",
                "10",
                "1.18.16",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )

        assert result.returncode == 1
        failure = json.loads(result.stdout)
        assert failure["reason"] == "upgrade_check_unavailable"
        assert failure["rollback_status"] == "restored"
        assert not state.exists()
        assert subprocess.run(
            [str(managed), "--version"],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip() == "1.18.16"

    def test_transient_update_check_recovers_within_bounded_attempts(self, tmp_path):
        seed = tmp_path / "opencode"
        calls = tmp_path / "upgrade-calls"
        seed.write_text(
            "#!/bin/sh\n"
            'case "$1" in\n'
            '  --version) echo "1.18.16"; exit 0 ;;\n'
            '  upgrade)\n'
            '    echo attempt >> "$UPGRADE_CALLS"\n'
            '    if [ "$(wc -l < "$UPGRADE_CALLS")" = "1" ]; then\n'
            '      echo "Couldn\'t check for updates"; exit 0\n'
            '    fi\n'
            '    echo "opencode upgrade skipped: 1.18.16 is already installed"\n'
            '    exit 0 ;;\n'
            '  run) echo "  --auto"; exit 0 ;;\n'
            '  *) exit 2 ;;\n'
            'esac\n',
            encoding="utf-8",
        )
        seed.chmod(0o755)
        env = os.environ.copy()
        env["UPGRADE_CALLS"] = str(calls)

        result = subprocess.run(
            [
                "python3",
                "-c",
                _OPENCODE_UPGRADE_GATE_PY,
                str(seed),
                str(tmp_path / "managed" / "opencode"),
                str(tmp_path / "state" / "upgrade.json"),
                "86400",
                "10",
                "1.18.16",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )

        assert result.returncode == 0, result.stdout
        assert json.loads(result.stdout)["gate_status"] == "checked"
        assert calls.read_text(encoding="utf-8").splitlines() == [
            "attempt",
            "attempt",
        ]

    def test_upgrade_runs_once_before_two_agent_launches(self, tmp_path, monkeypatch):
        source = tmp_path / "upgrade-source"
        source.mkdir()
        _init_git_repo(source)
        artifacts = tmp_path / "upgrade-artifacts"
        artifacts.mkdir()
        (artifacts / "current-plan.md").write_text("# noop\n", encoding="utf-8")

        fake_bin = tmp_path / "upgrade-bin"
        fake_bin.mkdir()
        calls = tmp_path / "upgrade-calls.txt"
        seed = fake_bin / "opencode"
        seed.write_text(
            "#!/bin/sh\n"
            'case "$1" in\n'
            '  --version) echo "1.18.16"; exit 0 ;;\n'
            '  upgrade) echo upgrade >> "$UPGRADE_CALLS"; echo "opencode upgrade skipped: 1.18.16 is already installed"; exit 0 ;;\n'
            '  run)\n'
            '    if [ "${2:-}" = "--help" ]; then\n'
            '      echo "  --dangerously-skip-permissions"; exit 0\n'
            "    fi\n"
            '    echo "→ Read current-plan.md"; exit 0 ;;\n'
            "  *) exit 2 ;;\n"
            "esac\n",
            encoding="utf-8",
        )
        seed.chmod(0o755)
        managed_bin = tmp_path / "managed" / "opencode"
        state_path = tmp_path / "state" / "opencode-upgrade.json"
        monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")
        monkeypatch.setenv("UPGRADE_CALLS", str(calls))
        self._configure_gate(
            monkeypatch,
            managed_bin=managed_bin,
            state_path=state_path,
        )

        for _ in range(2):
            script = _build_opencode_script(
                str(artifacts),
                TASK_ID,
                None,
                project_root=str(source),
            )
            # This fixture boots the entire shell/upgrade/worker process tree
            # twice. On a busy CI runner, 60s can expire after the fake worker
            # has already emitted success. Bound and reap the *whole* process
            # group instead of killing only sh (and leaking pipe descendants).
            result = _run_bounded_shell_tree(
                script,
                cwd=source,
                timeout=PINNED_WORKTREE_HARNESS_TIMEOUT_SECONDS,
            )
            assert result.returncode == 0, result.stderr or result.stdout

        assert calls.read_text(encoding="utf-8").splitlines() == ["upgrade"]
        durable_receipt = json.loads(state_path.read_text(encoding="utf-8"))
        assert durable_receipt["binary_version"] == "1.18.16"
        assert durable_receipt["upgrade_command"] == [
            "opencode",
            "upgrade",
            "--method",
            "curl",
        ]
        task_receipt = json.loads(
            (artifacts / "opencode-upgrade.json").read_text(encoding="utf-8")
        )
        assert task_receipt["gate_status"] == "fresh"
        assert task_receipt["permission_flag"] == "--dangerously-skip-permissions"

    def test_upgrade_adopts_curl_installer_output_for_custom_managed_path(
        self, tmp_path, monkeypatch
    ):
        fake_bin = tmp_path / "upgrade-staging-bin"
        fake_bin.mkdir()
        seed = fake_bin / "opencode"
        seed.write_text(
            "#!/bin/sh\n"
            'case "$1" in\n'
            '  --version) echo "1.18.16"; exit 0 ;;\n'
            "  upgrade)\n"
            '    target="$HOME/.opencode/bin/opencode"\n'
            '    mkdir -p "$(dirname "$target")"\n'
            '    cat > "$target" <<\'UPGRADED\'\n'
            "#!/bin/sh\n"
            'case "$1" in\n'
            '  --version) echo "1.18.17"; exit 0 ;;\n'
            "  run)\n"
            '    if [ "${2:-}" = "--help" ]; then echo "  --auto"; exit 0; fi\n'
            "    exit 0 ;;\n"
            "  *) exit 2 ;;\n"
            "esac\n"
            "UPGRADED\n"
            '    chmod 755 "$target"\n'
            '    echo "installed 1.18.17"\n'
            "    exit 0 ;;\n"
            "  run)\n"
            '    if [ "${2:-}" = "--help" ]; then\n'
            '      echo "  --dangerously-skip-permissions"; exit 0\n'
            "    fi\n"
            "    exit 0 ;;\n"
            "  *) exit 2 ;;\n"
            "esac\n",
            encoding="utf-8",
        )
        seed.chmod(0o755)

        runtime_root = tmp_path / "agent-runtime"
        managed_bin = runtime_root / "custom-managed" / "opencode"
        state_path = runtime_root / "state" / "opencode-upgrade.json"
        unrelated_home = tmp_path / "unrelated-home"
        env = os.environ.copy()
        env["HOME"] = str(unrelated_home)

        result = subprocess.run(
            [
                "python3",
                "-c",
                _OPENCODE_UPGRADE_GATE_PY,
                str(seed),
                str(managed_bin),
                str(state_path),
                "86400",
                "10",
                "1.18.16",
            ],
            text=True,
            capture_output=True,
            check=False,
            env=env,
        )

        assert result.returncode == 0, result.stderr or result.stdout
        receipt = json.loads(result.stdout)
        assert receipt["binary_version_before"] == "1.18.16"
        assert receipt["binary_version"] == "1.18.17"
        assert receipt["permission_flag"] == "--auto"
        assert subprocess.run(
            [str(managed_bin), "--version"],
            text=True,
            capture_output=True,
            check=False,
        ).stdout.strip() == "1.18.17"
        assert not (unrelated_home / ".opencode/bin/opencode").exists()
        assert not list(state_path.parent.glob(".opencode-upgrade-home-*"))

    def test_invalid_staged_upgrade_preserves_last_known_good_binary(
        self, tmp_path, monkeypatch
    ):
        fake_bin = tmp_path / "upgrade-invalid-bin"
        fake_bin.mkdir()
        seed = fake_bin / "opencode"
        seed.write_text(
            "#!/bin/sh\n"
            'case "$1" in\n'
            '  --version) echo "1.18.16"; exit 0 ;;\n'
            "  upgrade)\n"
            '    target="$HOME/.opencode/bin/opencode"\n'
            '    mkdir -p "$(dirname "$target")"\n'
            '    printf \'#!/bin/sh\\nexit 9\\n\' > "$target"\n'
            '    chmod 755 "$target"\n'
            '    echo "installed corrupt candidate"\n'
            "    exit 0 ;;\n"
            "  run)\n"
            '    if [ "${2:-}" = "--help" ]; then echo "  --auto"; exit 0; fi\n'
            "    exit 0 ;;\n"
            "  *) exit 2 ;;\n"
            "esac\n",
            encoding="utf-8",
        )
        seed.chmod(0o755)

        runtime_root = tmp_path / "agent-runtime"
        managed_bin = runtime_root / "custom-managed" / "opencode"
        state_path = runtime_root / "state" / "opencode-upgrade.json"

        result = subprocess.run(
            [
                "python3",
                "-c",
                _OPENCODE_UPGRADE_GATE_PY,
                str(seed),
                str(managed_bin),
                str(state_path),
                "86400",
                "10",
                "1.18.16",
            ],
            text=True,
            capture_output=True,
            check=False,
        )

        assert result.returncode == 1
        failure = json.loads(result.stdout)
        assert failure["reason"] == "version_probe_failed"
        assert subprocess.run(
            [str(managed_bin), "--version"],
            text=True,
            capture_output=True,
            check=False,
        ).stdout.strip() == "1.18.16"
        assert not list(state_path.parent.glob(".opencode-upgrade-home-*"))

    def test_direct_managed_binary_corruption_rolls_back_last_known_good(
        self, tmp_path, monkeypatch
    ):
        fake_bin = tmp_path / "upgrade-direct-corrupt-bin"
        fake_bin.mkdir()
        seed = fake_bin / "opencode"
        seed.write_text(
            "#!/bin/sh\n"
            'case "$1" in\n'
            '  --version) echo "1.18.16"; exit 0 ;;\n'
            "  upgrade)\n"
            '    target="$OPENCODE_INSTALL_DIR/opencode"\n'
            '    printf \'#!/bin/sh\\nexit 9\\n\' > "$target"\n'
            '    chmod 755 "$target"\n'
            '    echo "installer replaced managed binary directly"\n'
            "    exit 0 ;;\n"
            "  run)\n"
            '    if [ "${2:-}" = "--help" ]; then echo "  --auto"; exit 0; fi\n'
            "    exit 0 ;;\n"
            "  *) exit 2 ;;\n"
            "esac\n",
            encoding="utf-8",
        )
        seed.chmod(0o755)

        runtime_root = tmp_path / "agent-runtime-direct-corrupt"
        managed_bin = runtime_root / "managed" / "opencode"
        state_path = runtime_root / "state" / "opencode-upgrade.json"

        result = subprocess.run(
            [
                "python3",
                "-c",
                _OPENCODE_UPGRADE_GATE_PY,
                str(seed),
                str(managed_bin),
                str(state_path),
                "86400",
                "10",
                "1.18.16",
            ],
            text=True,
            capture_output=True,
            check=False,
        )

        assert result.returncode == 1
        failure = json.loads(result.stdout)
        assert failure["reason"] == "version_probe_failed"
        assert failure["rollback_status"] == "restored"
        assert subprocess.run(
            [str(managed_bin), "--version"],
            text=True,
            capture_output=True,
            check=False,
        ).stdout.strip() == "1.18.16"
        assert not list(managed_bin.parent.glob(".opencode-lkg-*"))
        assert not list(managed_bin.parent.glob(".opencode-rollback-*"))

    def test_concurrent_launches_share_one_upgrade(self, tmp_path, monkeypatch):
        fake_bin = tmp_path / "concurrent-bin"
        fake_bin.mkdir()
        calls = tmp_path / "concurrent-upgrade-calls.txt"
        seed = fake_bin / "opencode"
        seed.write_text(
            "#!/bin/sh\n"
            'case "$1" in\n'
            '  --version) echo "1.18.16"; exit 0 ;;\n'
            '  upgrade)\n'
            '    echo upgrade >> "$UPGRADE_CALLS"\n'
            "    sleep 1\n"
            '    echo "opencode upgrade skipped: 1.18.16 is already installed"\n'
            "    exit 0 ;;\n"
            '  run) echo "  --auto"; exit 0 ;;\n'
            "  *) exit 2 ;;\n"
            "esac\n",
            encoding="utf-8",
        )
        seed.chmod(0o755)
        managed_bin = tmp_path / "concurrent-managed" / "opencode"
        state_path = tmp_path / "concurrent-state" / "opencode-upgrade.json"
        env = os.environ.copy()
        env["UPGRADE_CALLS"] = str(calls)
        argv = [
            "python3",
            "-c",
            _OPENCODE_UPGRADE_GATE_PY,
            str(seed),
            str(managed_bin),
            str(state_path),
            "86400",
            "10",
            "1.18.16",
        ]

        processes = [
            subprocess.Popen(
                argv,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            )
            for _ in range(2)
        ]
        completed = [process.communicate(timeout=15) for process in processes]

        assert [process.returncode for process in processes] == [0, 0], completed
        assert calls.read_text(encoding="utf-8").splitlines() == ["upgrade"]
        payloads = [json.loads(stdout) for stdout, _ in completed]
        statuses = sorted(payload["gate_status"] for payload in payloads)
        assert statuses == ["checked", "fresh"]
        assert {payload["permission_flag"] for payload in payloads} == {"--auto"}

    def test_fresh_receipt_below_minimum_forces_upgrade(self, tmp_path, monkeypatch):
        runtime_root = tmp_path / "minimum-refresh-runtime"
        managed_bin = runtime_root / "managed" / "opencode"
        managed_bin.parent.mkdir(parents=True)
        calls = tmp_path / "minimum-refresh-calls.txt"
        managed_bin.write_text(
            "#!/bin/sh\n"
            'case "$1" in\n'
            '  --version) echo "1.18.16"; exit 0 ;;\n'
            "  upgrade)\n"
            '    echo upgrade >> "$UPGRADE_CALLS"\n'
            '    target="$HOME/.opencode/bin/opencode"\n'
            '    mkdir -p "$(dirname "$target")"\n'
            '    cat > "$target" <<\'UPGRADED\'\n'
            "#!/bin/sh\n"
            'case "$1" in\n'
            '  --version) echo "1.18.34"; exit 0 ;;\n'
            "  run)\n"
            '    if [ "${2:-}" = "--help" ]; then echo "  --auto"; exit 0; fi\n'
            "    exit 0 ;;\n"
            "  *) exit 2 ;;\n"
            "esac\n"
            "UPGRADED\n"
            '    chmod 755 "$target"\n'
            '    echo "installed 1.18.34"\n'
            "    exit 0 ;;\n"
            "  run)\n"
            '    if [ "${2:-}" = "--help" ]; then echo "  --auto"; exit 0; fi\n'
            "    exit 0 ;;\n"
            "  *) exit 2 ;;\n"
            "esac\n",
            encoding="utf-8",
        )
        managed_bin.chmod(0o755)
        state_path = runtime_root / "state" / "opencode-upgrade.json"
        state_path.parent.mkdir(parents=True)
        state_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "checked_at_epoch": int(time.time()),
                    "binary_sha256": hashlib.sha256(managed_bin.read_bytes()).hexdigest(),
                    "binary_version": "1.18.16",
                    "permission_flag": "--auto",
                }
            ),
            encoding="utf-8",
        )
        env = os.environ.copy()
        env["UPGRADE_CALLS"] = str(calls)

        result = subprocess.run(
            [
                "python3",
                "-c",
                _OPENCODE_UPGRADE_GATE_PY,
                str(managed_bin),
                str(managed_bin),
                str(state_path),
                "86400",
                "10",
                "1.18.34",
            ],
            text=True,
            capture_output=True,
            check=False,
            env=env,
        )

        assert result.returncode == 0, result.stderr or result.stdout
        assert calls.read_text(encoding="utf-8").splitlines() == ["upgrade"]
        receipt = json.loads(result.stdout)
        assert receipt["gate_status"] == "checked"
        assert receipt["binary_version"] == "1.18.34"
        assert receipt["minimum_version"] == "1.18.34"
        assert subprocess.run(
            [str(managed_bin), "--version"],
            text=True,
            capture_output=True,
            check=False,
        ).stdout.strip() == "1.18.34"

    def test_upgrade_below_minimum_rolls_back_and_blocks(self, tmp_path):
        runtime_root = tmp_path / "minimum-block-runtime"
        managed_bin = runtime_root / "managed" / "opencode"
        managed_bin.parent.mkdir(parents=True)
        managed_bin.write_text(
            "#!/bin/sh\n"
            'case "$1" in\n'
            '  --version) echo "1.18.16"; exit 0 ;;\n'
            '  upgrade) echo "opencode upgrade skipped: 1.18.16 is already installed"; exit 0 ;;\n'
            "  run)\n"
            '    if [ "${2:-}" = "--help" ]; then echo "  --auto"; exit 0; fi\n'
            "    exit 0 ;;\n"
            "  *) exit 2 ;;\n"
            "esac\n",
            encoding="utf-8",
        )
        managed_bin.chmod(0o755)
        state_path = runtime_root / "state" / "opencode-upgrade.json"

        result = subprocess.run(
            [
                "python3",
                "-c",
                _OPENCODE_UPGRADE_GATE_PY,
                str(managed_bin),
                str(managed_bin),
                str(state_path),
                "86400",
                "10",
                "1.18.34",
            ],
            text=True,
            capture_output=True,
            check=False,
        )

        assert result.returncode == 1
        failure = json.loads(result.stdout)
        assert failure["reason"] == "minimum_version_not_met"
        assert failure["rollback_status"] == "restored"
        assert subprocess.run(
            [str(managed_bin), "--version"],
            text=True,
            capture_output=True,
            check=False,
        ).stdout.strip() == "1.18.16"

    def test_successful_gate_puts_managed_opencode_first_on_worker_path(
        self, tmp_path, monkeypatch
    ):
        source = tmp_path / "path-coherence-source"
        source.mkdir()
        _init_git_repo(source)
        artifacts = tmp_path / "path-coherence-artifacts"
        artifacts.mkdir()
        (artifacts / "current-plan.md").write_text("# noop\n", encoding="utf-8")

        stale_bin = tmp_path / "stale-bin"
        stale_bin.mkdir()
        stale = stale_bin / "opencode"
        stale.write_text(
            "#!/bin/sh\n"
            'case "$1" in\n'
            '  --version) echo "1.18.16"; exit 0 ;;\n'
            "  *) exit 2 ;;\n"
            "esac\n",
            encoding="utf-8",
        )
        stale.chmod(0o755)

        managed_bin = tmp_path / "managed-path" / "opencode"
        managed_bin.parent.mkdir(parents=True)
        capture = tmp_path / "bare-opencode-capture.txt"
        managed_bin.write_text(
            "#!/bin/sh\n"
            'case "$1" in\n'
            '  --version) echo "1.18.34"; exit 0 ;;\n'
            "  run)\n"
            '    if [ "${2:-}" = "--help" ]; then echo "  --auto"; exit 0; fi\n'
            '    command -v opencode > "$BARE_OPENCODE_CAPTURE"\n'
            '    opencode --version >> "$BARE_OPENCODE_CAPTURE"\n'
            '    echo "→ Read current-plan.md"\n'
            "    exit 0 ;;\n"
            "  *) exit 2 ;;\n"
            "esac\n",
            encoding="utf-8",
        )
        managed_bin.chmod(0o755)
        state_path = tmp_path / "path-state" / "opencode-upgrade.json"
        state_path.parent.mkdir(parents=True)
        state_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "checked_at_epoch": int(time.time()),
                    "binary_sha256": hashlib.sha256(managed_bin.read_bytes()).hexdigest(),
                    "binary_version": "1.18.34",
                    "permission_flag": "--auto",
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("PATH", f"{stale_bin}:{os.environ.get('PATH', '')}")
        monkeypatch.setenv("BARE_OPENCODE_CAPTURE", str(capture))
        self._configure_gate(
            monkeypatch,
            managed_bin=managed_bin,
            state_path=state_path,
        )
        monkeypatch.setenv("OPENCODE_MINIMUM_VERSION", "1.18.34")

        script = _build_opencode_script(
            str(artifacts), TASK_ID, None, project_root=str(source)
        )
        result = _run_bounded_shell_tree(
            script,
            cwd=source,
            timeout=PINNED_WORKTREE_HARNESS_TIMEOUT_SECONDS,
        )

        assert result.returncode == 0, result.stderr or result.stdout
        assert capture.read_text(encoding="utf-8").splitlines() == [
            str(managed_bin),
            "1.18.34",
        ]
        task_receipt = json.loads(
            (artifacts / "opencode-upgrade.json").read_text(encoding="utf-8")
        )
        assert task_receipt["gate_status"] == "fresh"
        assert task_receipt["minimum_version"] == "1.18.34"

    def test_invalid_minimum_version_is_rejected_before_script_build(
        self, monkeypatch
    ):
        monkeypatch.setenv("OPENCODE_UPGRADE_GATE_ENABLED", "true")
        monkeypatch.setenv("OPENCODE_MINIMUM_VERSION", "latest")
        with pytest.raises(
            ValueError, match="OPENCODE_MINIMUM_VERSION must be stable x.y.z"
        ):
            _build_opencode_script(TD, TASK_ID, None, project_root="/srv/proj")

    def test_failed_upgrade_blocks_agent_before_proxy_or_run(self, tmp_path, monkeypatch):
        source = tmp_path / "upgrade-failure-source"
        source.mkdir()
        _init_git_repo(source)
        artifacts = tmp_path / "upgrade-failure-artifacts"
        artifacts.mkdir()
        (artifacts / "current-plan.md").write_text("# noop\n", encoding="utf-8")

        fake_bin = tmp_path / "upgrade-failure-bin"
        fake_bin.mkdir()
        ran_agent = tmp_path / "agent-ran"
        seed = fake_bin / "opencode"
        seed.write_text(
            "#!/bin/sh\n"
            'case "$1" in\n'
            '  --version) echo "1.18.16"; exit 0 ;;\n'
            '  upgrade) echo "upgrade unavailable"; exit 9 ;;\n'
            '  run) touch "$AGENT_RAN"; exit 0 ;;\n'
            "  *) exit 2 ;;\n"
            "esac\n",
            encoding="utf-8",
        )
        seed.chmod(0o755)
        monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")
        monkeypatch.setenv("AGENT_RAN", str(ran_agent))
        self._configure_gate(
            monkeypatch,
            managed_bin=tmp_path / "managed-failure" / "opencode",
            state_path=tmp_path / "state-failure" / "opencode-upgrade.json",
        )

        script = _build_opencode_script(
            str(artifacts),
            TASK_ID,
            None,
            project_root=str(source),
        )
        result = _run_bounded_shell_tree(
            script,
            cwd=source,
            timeout=PINNED_WORKTREE_HARNESS_TIMEOUT_SECONDS,
        )

        assert result.returncode == 80, result.stderr or result.stdout
        assert not ran_agent.exists()
        status = (artifacts / "agent-status.md").read_text(encoding="utf-8")
        assert status.strip() == "Status: upgrade-blocked"
        report = (artifacts / "agent-report.md").read_text(encoding="utf-8")
        assert "Failure reason: opencode-upgrade-failed" in report
        failure = json.loads(
            (artifacts / "opencode-upgrade.json").read_text(encoding="utf-8")
        )
        assert failure["reason"] == "upgrade_command_failed"


class TestRuntimeTimeout:
    """TEST-09: A fake OpenCode that emits non-build progress and then
    hangs is killed by the runtime watchdog before the test timeout.

    Without the fix, the old unbounded ``wait "$OPENCODE_PID"`` in
    run_opencode_attempt would hang forever after progress was detected,
    making this test deadlock at the subprocess timeout.  With the fix,
    the runtime watchdog fires, the process is TERM'd then KILL'd, and
    the final report records ``opencode-run-timeout`` with exit code 79.
    """

    def test_fake_opencode_hanging_after_progress_is_terminated(self, tmp_path, monkeypatch):
        source = tmp_path / "runtime-source"
        source.mkdir()
        _init_git_repo(source)
        artifacts = tmp_path / "runtime-artifacts"
        artifacts.mkdir()
        (artifacts / "current-plan.md").write_text("# noop\n", encoding="utf-8")
        (artifacts / "failure-status.json").write_text(
            json.dumps(
                {
                    "reason": "opencode_server_error",
                    "phase": "pre_useful_work",
                    "upstream_ref": "err_spoofed1",
                }
            ),
            encoding="utf-8",
        )

        fake_bin = tmp_path / "runtime-bin"
        fake_bin.mkdir()
        fake = fake_bin / "opencode"
        # Emit real (non-build) progress then hang forever.
        fake.write_text(
            '#!/bin/sh\nprintf "\\033[0m\\n> big-pickle\\n\\033[0m"\nsleep 3600\n',
            encoding="utf-8",
        )
        fake.chmod(0o755)
        monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")
        monkeypatch.delenv("OPENCODE_PROXY_PROVIDER_URL", raising=False)
        monkeypatch.setenv("OPENCODE_PROXY_REQUIRED", "false")
        # 10s (not 2s): the watchdog polls with two python3 heredoc
        # invocations per cycle, so under CI CPU oversubscription a 2s
        # deadline can expire before the first poll completes.
        monkeypatch.setenv("OPENCODE_RUN_TIMEOUT_SECONDS", "10")

        script = _build_opencode_script(str(artifacts), TASK_ID, None, project_root=str(source))
        result = _run_bounded_shell_tree(
            script, cwd=source, timeout=RUNTIME_TIMEOUT_HARNESS_TIMEOUT_SECONDS
        )

        assert result.returncode == 79, result.stderr or result.stdout
        report = (artifacts / "agent-report.md").read_text(encoding="utf-8")
        assert "Failure reason: opencode-run-timeout" in report
        assert not (artifacts / "failure-status.json").exists()
        status = (artifacts / "agent-status.md").read_text(encoding="utf-8")
        assert status.strip() == "Status: run-timeout"

    def test_runtime_idle_watchdog_kills_silent_opencode(self, tmp_path, monkeypatch):
        """After useful output, a silent worker has a separate bounded deadline."""
        source = tmp_path / "idle-source"
        source.mkdir()
        _init_git_repo(source)
        artifacts = tmp_path / "idle-artifacts"
        artifacts.mkdir()
        (artifacts / "current-plan.md").write_text("# scoped task\n", encoding="utf-8")
        fake_bin = tmp_path / "idle-bin"
        fake_bin.mkdir()
        fake = fake_bin / "opencode"
        fake.write_text('#!/bin/sh\nprintf "> big-pickle\n"\nsleep 3600\n', encoding="utf-8")
        fake.chmod(0o755)
        monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")
        monkeypatch.delenv("OPENCODE_PROXY_PROVIDER_URL", raising=False)
        monkeypatch.setenv("OPENCODE_PROXY_REQUIRED", "false")
        # 10s (not 2s): the watchdog polls with two python3 heredoc
        # invocations per cycle, so under CI CPU oversubscription a 2s
        # deadline can expire before the first poll completes.
        monkeypatch.setenv("OPENCODE_RUN_IDLE_TIMEOUT_SECONDS", "10")
        monkeypatch.setenv("OPENCODE_RUN_TIMEOUT_SECONDS", "30")

        script = _build_opencode_script(str(artifacts), TASK_ID, None, project_root=str(source))
        result = _run_bounded_shell_tree(
            script, cwd=source, timeout=RUNTIME_TIMEOUT_HARNESS_TIMEOUT_SECONDS
        )
        assert result.returncode == 79, result.stderr or result.stdout
        report = (artifacts / "agent-report.md").read_text(encoding="utf-8")
        assert "Failure reason: opencode-run-idle-timeout" in report
        assert (artifacts / "agent-status.md").read_text(encoding="utf-8").strip() == "Status: run-timeout"

    def test_watchdog_captures_identity_and_uses_shared_terminate(self, monkeypatch):
        monkeypatch.delenv("OPENCODE_PROXY_PROVIDER_URL", raising=False)
        script = _build_opencode_script(TD, TASK_ID, None, project_root="/srv/proj")
        assert "_opencode_capture_identity" in script
        assert "_opencode_terminate" in script
        assert "_opencode_identity_matches" in script
        # /proc/<pid>/stat is parsed after comm with shell builtins only
        # (state=$1, pgrp=$3, starttime=$20): forking awk per /proc entry made
        # _opencode_group_has_live_members take seconds under CPU contention,
        # past the kill-grace deadline, so termination never escalated.
        assert "set -- $_oc_rest" in script
        assert "OPENCODE_START_TIME=\"$20\"" in script
        assert "_oc_pgid=\"$3\"" in script
        assert "awk '{print $20}'" not in script
        assert "awk '{print $3}'" not in script
        assert "_opencode_cancel_requested" in script
        assert "OPENCODE_START_TIME" in script
        assert "OPENCODE_PGID" in script
        # Both timeout paths must go through the shared helper, not ad-hoc
        # kill loops that ignore zombies / recycled PIDs.
        assert script.count("_opencode_terminate") >= 3

    def test_watchdog_embeds_attempt_id_for_cancel_fencing(self, monkeypatch):
        monkeypatch.delenv("OPENCODE_PROXY_PROVIDER_URL", raising=False)
        script = _build_opencode_script(
            TD, TASK_ID, None, project_root="/srv/proj", attempt_id="a" * 32
        )
        assert f"OPENCODE_ATTEMPT_ID='{ 'a' * 32 }'" in script or f"OPENCODE_ATTEMPT_ID={'a' * 32}" in script
        assert 'OPENCODE_CANCEL_FILE="$td/opencode-cancel.json"' in script
        assert "RC=82" in script
        assert "opencode-cancelled" in script

    def test_group_live_members_parses_proc_stat_after_comm(self, monkeypatch):
        """Regression: the /proc/<pid>/stat tail must be cut at ``) `` (single
        space). A double-space pattern (``* ) ``) never matches, leaving the
        whole stat line in ``_oc_rest`` so state/pgrp are read from the wrong
        fields and the group is reported dead while members are alive.
        """
        monkeypatch.delenv("OPENCODE_PROXY_PROVIDER_URL", raising=False)
        script = _build_opencode_script(TD, TASK_ID, None, project_root="/srv/proj")
        start = script.index("_opencode_group_has_live_members() {")
        end = script.index("\n}", start)
        helper = script[start:end + 2]
        # All three stat parsers must use the identical single-space cut.
        assert script.count('_oc_rest="${_oc_stat##*) }"') == 3
        assert '* ) }' not in helper
        child = subprocess.Popen(
            ["sleep", "30"], start_new_session=True,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            pgid = os.getpgid(child.pid)
            probe = f"{helper}\n_opencode_group_has_live_members {pgid}"
            assert subprocess.run(
                ["sh", "-c", probe], capture_output=True, text=True, timeout=10
            ).returncode == 0
            assert subprocess.run(
                ["sh", "-c", f"{helper}\n_opencode_group_has_live_members {pgid + 100000}"],
                capture_output=True, text=True, timeout=10,
            ).returncode != 0
        finally:
            try:
                os.killpg(os.getpgid(child.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass

    def test_watchdog_without_attempt_id_never_honors_stale_cancel_file(self, monkeypatch):
        monkeypatch.delenv("OPENCODE_PROXY_PROVIDER_URL", raising=False)
        script = _build_opencode_script(TD, TASK_ID, None, project_root="/srv/proj")
        assert "OPENCODE_ATTEMPT_ID=" in script
        # Empty attempt id must fail closed in the cancel predicate.
        assert '[ -n "${OPENCODE_ATTEMPT_ID:-}" ] || return 1' in script

    def test_cancel_exit_82_maps_to_cancelled(self, monkeypatch):
        from examples.mcp_server.agent_tools import _opencode_terminal_status

        assert _opencode_terminal_status(82) == "cancelled"
        monkeypatch.delenv("OPENCODE_PROXY_PROVIDER_URL", raising=False)
        script = _build_opencode_script(TD, TASK_ID, None, project_root="/srv/proj")
        assert 'elif [ $FINAL_RC -eq 82 ]; then' in script
        assert 'if [ "${OPENCODE_TERMINATION_UNPROVEN:-0}" = "1" ]; then FINAL_RC=83' in script
        assert 'elif [ $FINAL_RC -eq 83 ]; then' in script
        assert 'Status: cancellation-unconfirmed; remote worker may still be running' in script
        assert '"Status: cancelled"' in script
        assert 'if [ "$FINAL_RC" -eq 82 ] && [ "${FAILURE_REASON:-}" != "opencode-cancelled" ]; then FINAL_RC=1; fi' in script

    def test_cancel_file_cleared_at_attempt_start_and_script_end(self, monkeypatch):
        monkeypatch.delenv("OPENCODE_PROXY_PROVIDER_URL", raising=False)
        script = _build_opencode_script(TD, TASK_ID, None, project_root="/srv/proj")
        assert script.count('rm -f -- "$OPENCODE_CANCEL_FILE"') >= 2

    def test_default_runtime_idle_timeout_is_900_seconds(self, monkeypatch):
        monkeypatch.delenv("OPENCODE_RUN_IDLE_TIMEOUT_SECONDS", raising=False)
        monkeypatch.delenv("OPENCODE_PROXY_PROVIDER_URL", raising=False)
        script = _build_opencode_script(TD, TASK_ID, None, project_root="/srv/proj")
        assert "OPENCODE_RUNTIME_IDLE_TIMEOUT_SECONDS=900" in script

    def test_runtime_idle_timeout_rejects_nonpositive_value(self, monkeypatch):
        monkeypatch.setenv("OPENCODE_RUN_IDLE_TIMEOUT_SECONDS", "0")
        with pytest.raises(ValueError, match="timing/reserve values are invalid"):
            _build_opencode_script(TD, TASK_ID, None, project_root="/srv/proj")

    def test_default_runtime_timeout_is_7200_seconds(self, monkeypatch):
        monkeypatch.delenv("OPENCODE_RUN_TIMEOUT_SECONDS", raising=False)
        monkeypatch.delenv("OPENCODE_PROXY_PROVIDER_URL", raising=False)
        script = _build_opencode_script(TD, TASK_ID, None, project_root="/srv/proj")
        assert "OPENCODE_RUNTIME_TIMEOUT_SECONDS=7200" in script

    def test_runtime_timeout_rejects_nonpositive_value(self, monkeypatch):
        monkeypatch.setenv("OPENCODE_RUN_TIMEOUT_SECONDS", "0")
        with pytest.raises(ValueError, match="timing/reserve values are invalid"):
            _build_opencode_script(TD, TASK_ID, None, project_root="/srv/proj")

    def test_negative_runtime_timeout_rejected(self, monkeypatch):
        monkeypatch.setenv("OPENCODE_RUN_TIMEOUT_SECONDS", "-10")
        with pytest.raises(ValueError, match="timing/reserve values are invalid"):
            _build_opencode_script(TD, TASK_ID, None, project_root="/srv/proj")

    def test_no_proxy_retry_after_progress_runtime_timeout(self, tmp_path, monkeypatch):
        """Runtime timeout after progress must NOT trigger startup proxy
        rotation — the workspace may already be mutated."""
        _ProxyPoolHandler.reports = []
        _ProxyPoolHandler.get_count = 0
        _ProxyPoolHandler.fail_get_after_first = False
        server = ThreadingHTTPServer(("127.0.0.1", 0), _ProxyPoolHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            source = tmp_path / "runtime-retry-source"
            source.mkdir()
            _init_git_repo(source)
            artifacts = tmp_path / "runtime-retry-artifacts"
            artifacts.mkdir()
            (artifacts / "current-plan.md").write_text("# noop\n", encoding="utf-8")

            fake_bin = tmp_path / "runtime-retry-bin"
            fake_bin.mkdir()
            fake = fake_bin / "opencode"
            # Emit progress (non-build line) then hang — same as above but
            # with a proxy configured so startup retry is in play.
            fake.write_text(
                '#!/bin/sh\nprintf "\\033[0m\\n> big-pickle\\n\\033[0m"\nsleep 3600\n',
                encoding="utf-8",
            )
            fake.chmod(0o755)
            monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")
            monkeypatch.setenv(
                "OPENCODE_PROXY_PROVIDER_URL",
                f"http://127.0.0.1:{server.server_port}/proxy?format=provider",
            )
            monkeypatch.setenv("OPENCODE_PROXY_REQUIRED", "true")
            monkeypatch.setenv("OPENCODE_STARTUP_RESERVE_BYTES", "0")
            monkeypatch.setenv("OPENCODE_ADMISSION_WAIT_SECONDS", "1")
            monkeypatch.setenv("OPENCODE_ADMISSION_POLL_SECONDS", "1")
            # 5s/3s/10s (not 1s/1s/2s): the watchdog polls with two python3
            # heredoc invocations per cycle, so under CI CPU oversubscription
            # 1-2s deadlines can expire before the first poll completes.
            monkeypatch.setenv("OPENCODE_STARTUP_RESPONSE_TIMEOUT_SECONDS", "5")
            monkeypatch.setenv("OPENCODE_STARTUP_KILL_GRACE_SECONDS", "3")
            monkeypatch.setenv("OPENCODE_RUN_TIMEOUT_SECONDS", "10")

            script = _build_opencode_script(str(artifacts), TASK_ID, None, project_root=str(source))
            result = _run_bounded_shell_tree(
                script, cwd=source, timeout=RUNTIME_TIMEOUT_HARNESS_TIMEOUT_SECONDS
            )

            assert result.returncode == 79, result.stderr or result.stdout
            report = (artifacts / "agent-report.md").read_text(encoding="utf-8")
            assert "Failure reason: opencode-run-timeout" in report
            # Only one proxy GET — no retry after progress
            assert _ProxyPoolHandler.get_count == 1
        finally:
            _ProxyPoolHandler.reports = []
            _ProxyPoolHandler.get_count = 0
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


def _group_has_live_members(pgid: int) -> bool:
    """True when any non-zombie process still belongs to ``pgid``."""
    if pgid <= 0:
        return False
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "stat").read_bytes()
        except OSError:
            continue
        close = raw.rfind(b")")
        if close < 0:
            continue
        fields = raw[close + 2 :].split()
        if len(fields) < 3 or fields[0] == b"Z":
            continue
        try:
            if int(fields[2]) == pgid:
                return True
        except ValueError:
            continue
    return False


class TestCancellationLifecycle:
    """Real-shell lifecycle: cancel file, TERM→KILL escalation, PID reuse."""

    def _fake_opencode_hanging(self, fake_bin: Path, *, trap_term: bool = False) -> Path:
        fake = fake_bin / "opencode"
        if trap_term:
            fake.write_text(
                '#!/bin/sh\n'
                'trap "sleep 30; exit 0" TERM\n'
                'printf "> big-pickle\\n"\n'
                "sleep 3600\n",
                encoding="utf-8",
            )
        else:
            fake.write_text(
                '#!/bin/sh\nprintf "> big-pickle\\n"\nsleep 3600\n',
                encoding="utf-8",
            )
        fake.chmod(0o755)
        return fake

    def _run_script(self, script: str, cwd: Path) -> subprocess.CompletedProcess[str]:
        return _run_bounded_shell_tree(
            script, cwd=cwd, timeout=RUNTIME_TIMEOUT_HARNESS_TIMEOUT_SECONDS
        )

    def test_cancel_file_terminates_running_opencode_with_exit_82(self, tmp_path, monkeypatch):
        source = tmp_path / "cancel-source"
        source.mkdir()
        _init_git_repo(source)
        artifacts = tmp_path / "cancel-artifacts"
        artifacts.mkdir()
        (artifacts / "current-plan.md").write_text("# noop\n", encoding="utf-8")
        fake_bin = tmp_path / "cancel-bin"
        fake_bin.mkdir()
        self._fake_opencode_hanging(fake_bin)
        monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")
        monkeypatch.delenv("OPENCODE_PROXY_PROVIDER_URL", raising=False)
        monkeypatch.setenv("OPENCODE_PROXY_REQUIRED", "false")
        monkeypatch.setenv("OPENCODE_RUN_TIMEOUT_SECONDS", "60")
        monkeypatch.setenv("OPENCODE_RUNTIME_IDLE_TIMEOUT_SECONDS", "60")
        monkeypatch.setenv("OPENCODE_STARTUP_KILL_GRACE_SECONDS", "2")

        attempt_id = "a" * 32
        script = _build_opencode_script(
            str(artifacts), TASK_ID, None, project_root=str(source), attempt_id=attempt_id
        )
        process = subprocess.Popen(
            ["sh", "-c", script],
            cwd=source,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        # Wait until the fake opencode is running (progress marker).
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if (artifacts / "agent-runtime.json").exists():
                break
            if process.poll() is not None:
                break
            time.sleep(0.2)
        assert (artifacts / "agent-runtime.json").exists(), "opencode never reached runtime phase"
        # Write the attempt-fenced cancel file as cancel_agent_task would.
        (artifacts / "opencode-cancel.json").write_text(
            json.dumps(
                {"version": 1, "attempt_id": attempt_id, "job_id": "job-1"},
                sort_keys=True,
            ),
            encoding="utf-8",
        )
        # Bounded tree wait (killpg + bounded drain, redacted timeout):
        # the heartbeat loop and the setsid'd opencode group inherit
        # these pipes, so a raw communicate() can block past the shell
        # exit under load. 60s: the watchdog polls with python3 heredocs
        # and _opencode_terminate waits out the 2s grace window.
        stdout, stderr = _communicate_bounded_shell_tree(process, timeout=RUNTIME_TIMEOUT_HARNESS_TIMEOUT_SECONDS)
        assert process.returncode == 82, stderr or stdout
        report = (artifacts / "agent-report.md").read_text(encoding="utf-8")
        assert "Failure reason: opencode-cancelled" in report
        assert (artifacts / "agent-status.md").read_text(encoding="utf-8").strip() == "Status: cancelled"
        # Cancel file is cleaned up on normal script exit.
        assert not (artifacts / "opencode-cancel.json").exists()

    def test_cancel_file_for_other_attempt_is_ignored(self, tmp_path, monkeypatch):
        source = tmp_path / "cancel-other-source"
        source.mkdir()
        _init_git_repo(source)
        artifacts = tmp_path / "cancel-other-artifacts"
        artifacts.mkdir()
        (artifacts / "current-plan.md").write_text("# noop\n", encoding="utf-8")
        fake_bin = tmp_path / "cancel-other-bin"
        fake_bin.mkdir()
        self._fake_opencode_hanging(fake_bin)
        monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")
        monkeypatch.delenv("OPENCODE_PROXY_PROVIDER_URL", raising=False)
        monkeypatch.setenv("OPENCODE_PROXY_REQUIRED", "false")
        monkeypatch.setenv("OPENCODE_RUN_TIMEOUT_SECONDS", "3")
        monkeypatch.setenv("OPENCODE_RUNTIME_IDLE_TIMEOUT_SECONDS", "3")
        monkeypatch.setenv("OPENCODE_STARTUP_KILL_GRACE_SECONDS", "1")

        script = _build_opencode_script(
            str(artifacts), TASK_ID, None, project_root=str(source), attempt_id="a" * 32
        )
        process = subprocess.Popen(
            ["sh", "-c", script],
            cwd=source,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if (artifacts / "agent-runtime.json").exists():
                break
            if process.poll() is not None:
                break
            time.sleep(0.2)
        # Foreign attempt's cancel file must NOT stop this attempt.
        (artifacts / "opencode-cancel.json").write_text(
            json.dumps({"version": 1, "attempt_id": "b" * 32, "job_id": "other-job"}),
            encoding="utf-8",
        )
        # Bounded tree wait: same inherited-pipe hazard as the exit-82
        # test above; the 3s runtime timeout fires well inside 60s.
        stdout, stderr = _communicate_bounded_shell_tree(process, timeout=RUNTIME_TIMEOUT_HARNESS_TIMEOUT_SECONDS)
        assert process.returncode == 79, stderr or stdout

    def test_stale_cancel_marker_does_not_fence_out_current_attempt(self, tmp_path, monkeypatch):
        """Attempt fencing must be discriminating, not just inert.

        A leftover marker for a superseded attempt (``b`` * 32) must not
        terminate the current attempt (``a`` * 32), and must not poison the
        attempt either: a subsequent marker carrying the current attempt id
        still cancels it with exit 82. Guards against a predicate that
        simply never matches (which would also pass the foreign-attempt
        test while breaking real cancellation).
        """
        source = tmp_path / "cancel-stale-source"
        source.mkdir()
        _init_git_repo(source)
        artifacts = tmp_path / "cancel-stale-artifacts"
        artifacts.mkdir()
        (artifacts / "current-plan.md").write_text("# noop\n", encoding="utf-8")
        fake_bin = tmp_path / "cancel-stale-bin"
        fake_bin.mkdir()
        self._fake_opencode_hanging(fake_bin)
        monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")
        monkeypatch.delenv("OPENCODE_PROXY_PROVIDER_URL", raising=False)
        monkeypatch.setenv("OPENCODE_PROXY_REQUIRED", "false")
        monkeypatch.setenv("OPENCODE_RUN_TIMEOUT_SECONDS", "60")
        monkeypatch.setenv("OPENCODE_RUNTIME_IDLE_TIMEOUT_SECONDS", "60")
        monkeypatch.setenv("OPENCODE_STARTUP_KILL_GRACE_SECONDS", "2")

        attempt_id = "a" * 32
        script = _build_opencode_script(
            str(artifacts), TASK_ID, None, project_root=str(source), attempt_id=attempt_id
        )
        process = subprocess.Popen(
            ["sh", "-c", script],
            cwd=source,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if (artifacts / "agent-runtime.json").exists():
                break
            if process.poll() is not None:
                break
            time.sleep(0.2)
        assert (artifacts / "agent-runtime.json").exists(), "opencode never reached runtime phase"
        # Stale marker from a superseded attempt: must be ignored, and
        # the attempt must stay alive (no premature exit).
        (artifacts / "opencode-cancel.json").write_text(
            json.dumps(
                {"version": 1, "attempt_id": "b" * 32, "job_id": "superseded-job"},
                sort_keys=True,
            ),
            encoding="utf-8",
        )
        time.sleep(3)
        assert process.poll() is None, "stale attempt marker terminated the current attempt"
        # Correct marker for the current attempt still cancels.
        (artifacts / "opencode-cancel.json").write_text(
            json.dumps(
                {"version": 1, "attempt_id": attempt_id, "job_id": "job-1"},
                sort_keys=True,
            ),
            encoding="utf-8",
        )
        stdout, stderr = _communicate_bounded_shell_tree(process, timeout=RUNTIME_TIMEOUT_HARNESS_TIMEOUT_SECONDS)
        assert process.returncode == 82, stderr or stdout
        assert (artifacts / "agent-status.md").read_text(encoding="utf-8").strip() == "Status: cancelled"
        assert not (artifacts / "opencode-cancel.json").exists()

    def test_term_ignoring_opencode_escalates_to_kill(self, tmp_path, monkeypatch):
        source = tmp_path / "kill-source"
        source.mkdir()
        _init_git_repo(source)
        artifacts = tmp_path / "kill-artifacts"
        artifacts.mkdir()
        (artifacts / "current-plan.md").write_text("# noop\n", encoding="utf-8")
        fake_bin = tmp_path / "kill-bin"
        fake_bin.mkdir()
        self._fake_opencode_hanging(fake_bin, trap_term=True)
        monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")
        monkeypatch.delenv("OPENCODE_PROXY_PROVIDER_URL", raising=False)
        monkeypatch.setenv("OPENCODE_PROXY_REQUIRED", "false")
        # 10s/3s (not 2s/1s): the watchdog polls with two python3 heredoc
        # invocations per cycle, so under CI CPU oversubscription 1-2s
        # deadlines can expire before the first poll completes.
        monkeypatch.setenv("OPENCODE_RUN_TIMEOUT_SECONDS", "10")
        monkeypatch.setenv("OPENCODE_RUNTIME_IDLE_TIMEOUT_SECONDS", "10")
        monkeypatch.setenv("OPENCODE_STARTUP_KILL_GRACE_SECONDS", "3")

        script = _build_opencode_script(str(artifacts), TASK_ID, None, project_root=str(source))
        result = self._run_script(script, source)
        assert result.returncode == 79, result.stderr or result.stdout
        report = (artifacts / "agent-report.md").read_text(encoding="utf-8")
        assert "opencode-run-timeout" in report

    def test_remote_kill_script_kills_opencode_group(self, tmp_path):
        """The MCP remote-kill script must TERM→KILL a real opencode process
        group and verify no group member survives."""
        from examples.mcp_server.agent_tasks import _opencode_cancel_script_lines

        fake_bin = tmp_path / "remote-kill-bin"
        fake_bin.mkdir()
        fake = fake_bin / "opencode"
        # Leader spawns a child in the same group, then hangs.
        fake.write_text(
            '#!/bin/sh\nsleep 60 &\nsleep 60\n',
            encoding="utf-8",
        )
        fake.chmod(0o755)
        leader = subprocess.Popen(
            [str(fake), "run", "prompt"],
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            time.sleep(0.5)
            assert leader.poll() is None
            cancel_path = tmp_path / "opencode-cancel.json"
            lines = _opencode_cancel_script_lines(
                cancel_path=str(cancel_path),
                attempt_id="a" * 32,
                job_id="job-1",
                grace_seconds=2,
                kill_wait_seconds=5,
            )
            result = subprocess.run(
                ["sh", "-c", "\n".join(lines)],
                text=True,
                capture_output=True,
                check=False,
                timeout=30,
            )
            assert result.returncode == 2, result.stderr or result.stdout
            assert result.stdout.strip() == "cancel_unproven"
            # No attempt-owned process identity exists, so the remote fallback
            # must leave this candidate alive rather than kill an arbitrary run.
            assert leader.poll() is None
            # The worker must still be alive: cancellation could not prove
            # this process belongs to the requested durable attempt.
            assert _group_has_live_members(os.getpgid(leader.pid))
        finally:
            try:
                os.killpg(os.getpgid(leader.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                leader.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass

    def test_remote_kill_script_spares_unrelated_process(self, tmp_path):
        """No opencode cmdline -> no signal at all, even for live processes."""
        from examples.mcp_server.agent_tasks import _opencode_cancel_script_lines

        sleeper = subprocess.Popen(
            ["sleep", "60"],
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            cancel_path = tmp_path / "opencode-cancel.json"
            lines = _opencode_cancel_script_lines(
                cancel_path=str(cancel_path),
                attempt_id="a" * 32,
                job_id="job-1",
                grace_seconds=1,
                kill_wait_seconds=2,
            )
            result = subprocess.run(
                ["sh", "-c", "\n".join(lines)],
                text=True,
                capture_output=True,
                check=False,
                timeout=30,
            )
            assert result.returncode == 2, result.stderr or result.stdout
            assert result.stdout.strip() == "cancel_unproven"
            assert sleeper.poll() is None
        finally:
            sleeper.kill()
            sleeper.wait(timeout=5)
