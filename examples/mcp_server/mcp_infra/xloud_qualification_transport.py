"""Bounded outer transport for an internally constructed qualification argv.

Not an MCP tool or a generic command endpoint. The adapter must independently
admit the fixed helper/image, daemon, state volume and read-only qualification
mode before calling this boundary. A local CLI failure proves no remote outcome.
"""
from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import cast

from examples.mcp_server.xloud_linked_proof import (
    ProofExpectation,
    ProofRejected,
    ValidatedProof,
    validate_qualification_envelope,
)

_MAX_ENVELOPE_BYTES = 16384


class _QualificationProtocol(asyncio.SubprocessProtocol):
    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.done: asyncio.Future[None] = loop.create_future()
        self.transport: asyncio.SubprocessTransport | None = None
        self.stdout = bytearray()
        self.eof: set[int] = set()
        self.failed = False

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = cast(asyncio.SubprocessTransport, transport)

    def pipe_data_received(self, fd: int, data: bytes) -> None:
        if self.failed:
            return
        # The fixed helper emits only one stdout record. Do not collect or
        # report stderr (which may contain credentials or untrusted traces).
        if fd != 1 or len(data) > _MAX_ENVELOPE_BYTES - len(self.stdout):
            self.failed = True
            if self.transport is not None:
                self.transport.close()
            return
        self.stdout.extend(data)

    def pipe_connection_lost(self, fd: int, exc: Exception | None) -> None:
        if exc is not None:
            self.failed = True
        self.eof.add(fd)

    def connection_lost(self, exc: Exception | None) -> None:
        if exc is not None:
            self.failed = True
        if not self.done.done():
            self.done.set_result(None)


async def run_linked_qualification(
    argv: Sequence[str],
    *,
    expected: ProofExpectation,
    expected_script_sha256: str,
    expected_directory_identity: str,
    timeout: float,
) -> ValidatedProof:
    """Accept only a complete, bounded helper response after local CLI exit.

    The caller supplies trusted fixed argv, never user-provided shell text.
    The monotonic clock covers process launch, output collection and exit.
    Closing the local subprocess transport does not cancel a remote Docker
    operation; on timeout/overflow no proof is returned and no retry is made.
    """
    if type(timeout) not in (int, float) or not 0 < timeout <= 900:
        raise ProofRejected("invalid qualification transport deadline")
    loop = asyncio.get_running_loop()
    protocol = _QualificationProtocol(loop)
    started = loop.time()
    try:
        async with asyncio.timeout(timeout):
            transport, _ = await loop.subprocess_exec(
                lambda: protocol, *argv, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            await protocol.done
        elapsed = loop.time() - started
        exit_code = transport.get_returncode()
        if (protocol.failed or not {1, 2}.issubset(protocol.eof)
                or exit_code is None or exit_code != 0 or elapsed > timeout):
            raise ProofRejected("qualification transport not complete")
        try:
            raw = protocol.stdout.decode("ascii")
        except UnicodeDecodeError:
            raise ProofRejected("invalid qualification transport encoding") from None
        return validate_qualification_envelope(
            raw, expected=expected, expected_script_sha256=expected_script_sha256,
            expected_directory_identity=expected_directory_identity,
            exit_code=exit_code, truncated=False, elapsed_seconds=elapsed,
        )
    except TimeoutError:
        raise ProofRejected("qualification transport deadline exceeded") from None
    except OSError:
        raise ProofRejected("qualification transport unavailable") from None
    finally:
        # Also runs on caller cancellation. asyncio owns the pipe handles and
        # child reaping; do not signal an independently discovered PID.
        if protocol.transport is not None:
            protocol.transport.close()
