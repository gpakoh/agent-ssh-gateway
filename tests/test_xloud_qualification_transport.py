"""Executable local transport tests; no Docker daemon or production credentials."""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

from examples.mcp_server.mcp_infra.xloud_qualification_transport import (
    run_linked_qualification,
)
from examples.mcp_server.xloud_linked_proof import ProofMode, ProofRejected
from tests.test_xloud_linked_proof import (
    DIRECTORY_IDENTITY,
    SCRIPT_DIGEST,
    expectation,
    qualification_frame,
    qualification_payload,
)


def frame(**changes):
    payload = qualification_payload(ProofMode.POSTACCEPTED)
    payload["elapsed_seconds"] = 0.0
    return qualification_frame(payload | changes)


def command(raw: str, *, prefix: str = "", suffix: str = "") -> tuple[str, ...]:
    return (sys.executable, "-c", f"import os, sys, time; {prefix}os.write(1, {raw.encode()!r}); {suffix}")


async def qualify(argv, *, timeout=15, **kwargs):
    return await run_linked_qualification(
        argv,
        **({
            "expected": expectation(ProofMode.POSTACCEPTED),
            "expected_script_sha256": SCRIPT_DIGEST,
            "expected_directory_identity": DIRECTORY_IDENTITY,
            "timeout": timeout,
        } | kwargs),
    )


@pytest.mark.asyncio
async def test_real_child_proof_is_bound_to_outer_transport():
    result = await qualify(command(frame()))
    assert result.mode is ProofMode.POSTACCEPTED
    assert result.stdout_sha256 == json.loads(frame())["stdout_sha256"]
    assert result.authorizes_mutation is False


@pytest.mark.asyncio
@pytest.mark.parametrize("argv", [
    command(frame(), suffix="sys.exit(1)"),
    command(frame(), prefix="os.write(2, b'sensitive synthetic text'); "),
    command(frame()[:-1]),
    command(frame() + "\n"),
    command(frame() + "x" * 16384),
    (sys.executable, "-c", "import os; os.write(1, b'\\xff')"),
    (sys.executable, "-c", "import os; os.write(2, b'x'*65536)"),
    command(frame(elapsed_seconds=30)),
    command(frame(directory_identity="9:9")),
    command(frame(script_sha256="0" * 64)),
    ("/nonexistent/gateway-proof-fixture",),
])
async def test_transport_refuses_bad_or_incomplete_evidence(argv):
    with pytest.raises(ProofRejected) as exc:
        await qualify(argv)
    assert "sensitive synthetic text" not in str(exc.value)
    assert "nonexistent/gateway-proof-fixture" not in str(exc.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", [0, -1, True, float("nan"), float("inf"), 901])
async def test_invalid_deadline_refused_before_launch(timeout, tmp_path):
    marker = tmp_path / "launched"
    argv = command(frame(), prefix=f"open({str(marker)!r}, 'w').close(); ")
    with pytest.raises(ProofRejected):
        await qualify(argv, timeout=timeout)
    assert not marker.exists()


async def wait_for_marker(path: Path) -> int:
    for _ in range(500):
        if path.exists() and path.stat().st_size:
            return int(path.read_text())
        await asyncio.sleep(0.01)
    pytest.fail("child never published fixture marker")


async def assert_reaped(pid: int) -> None:
    for _ in range(500):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        await asyncio.sleep(0.01)
    pytest.fail("owned local child was not reaped")


@pytest.mark.asyncio
async def test_timeout_after_complete_frame_never_accepts(tmp_path):
    marker = tmp_path / "pid"
    argv = command(
        frame(), suffix=f"open({str(marker)!r}, 'w').write(str(os.getpid())); time.sleep(30)",
    )
    task = asyncio.create_task(qualify(argv, timeout=3))
    pid = await wait_for_marker(marker)
    with pytest.raises(ProofRejected):
        await task
    await assert_reaped(pid)


@pytest.mark.asyncio
async def test_cancellation_closes_local_transport(tmp_path):
    marker = tmp_path / "pid"
    argv = command(
        frame(), suffix=f"open({str(marker)!r}, 'w').write(str(os.getpid())); time.sleep(30)",
    )
    task = asyncio.create_task(qualify(argv, timeout=10))
    pid = await wait_for_marker(marker)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await assert_reaped(pid)


@pytest.mark.asyncio
async def test_eof_without_exit_never_accepts(tmp_path):
    marker = tmp_path / "pid"
    argv = command(
        frame(), suffix="os.close(1); os.close(2); "
        f"open({str(marker)!r}, 'w').write(str(os.getpid())); time.sleep(30)",
    )
    task = asyncio.create_task(qualify(argv, timeout=3))
    pid = await wait_for_marker(marker)
    with pytest.raises(ProofRejected, match="deadline exceeded"):
        await task
    await assert_reaped(pid)


@pytest.mark.asyncio
async def test_oversized_output_aborts_before_child_exit():
    argv = (sys.executable, "-c", "import os, time; os.write(1, b'x'*65536); time.sleep(30)")
    with pytest.raises(ProofRejected, match="transport not complete"):
        await qualify(argv, timeout=10)


@pytest.mark.asyncio
async def test_complete_frame_in_separate_writes():
    raw = frame().encode()
    argv = (sys.executable, "-c", "import os, time; "
            f"os.write(1, {raw[:50]!r}); time.sleep(0.05); os.write(1, {raw[50:]!r})")
    result = await qualify(argv)
    assert result.mode is ProofMode.POSTACCEPTED
    assert result.authorizes_mutation is False
