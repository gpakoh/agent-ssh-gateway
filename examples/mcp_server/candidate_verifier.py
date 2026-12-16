"""Ephemeral verifier execution for trusted task-candidate delivery.

Required checks execute candidate-controlled code, so process isolation must
not be shared across verifications.  Every verification therefore runs in its
own disposable Docker container.  Candidate storage is mounted read-only; the
container receives no Docker socket, agent runtime, authoritative workspace,
OAuth data, registry data, or project-internal Docker networks.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import secrets
import shlex
import stat
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal

from tool_results import _redact_error_message

from examples.mcp_server.registered_source_clone import (
    RegisteredSourceCloneError,
    materialize_registered_commit_bundle,
)

logger = logging.getLogger(__name__)


class CandidateVerificationError(RuntimeError):
    """An isolated candidate verification failure safe to expose as denial.

    The failure carries a stable machine ``code``, a ``phase`` label, a
    ``retryable`` flag and sanitized, bounded ``details`` so a calling tool
    can map it into a structured MCP error without casting to a generic
    ``CHECK_FAILED`` and without surfacing raw verifier output.
    """

    def __init__(
        self,
        message: str,
        *,
        code: str = "CANDIDATE_VERIFICATION_FAILED",
        phase: str = "push_preflight",
        retryable: bool = False,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.phase = phase
        self.retryable = bool(retryable)
        self.details = dict(details) if details else {}


_VOLUME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_CONTAINER_NAME_PREFIX = "mcp-candidate-verifier"
_CONTAINER_SOURCE = "/candidate-src"

# Cap on the failed-check output tail a verifier returns.  The verifier only
# forwards a fixed number of bytes (see the script); this slices it further
# and redacts it before anything reaches a tool response.
_OUTPUT_TAIL_BYTES = 7000
_DETAIL_OUTPUT_CHARS = 4000
_MCP_VERIFY_EXIT_RE = re.compile(r"^MCP_VERIFY_EXIT=(\d+)$", re.MULTILINE)
_MCP_VERIFY_CHECK_RE = re.compile(r"^MCP_VERIFY_CHECK=(\d+)$", re.MULTILINE)
_MCP_VERIFY_ENV_STAGE_RE = re.compile(r"^MCP_VERIFY_ENV_STAGE=([a-z_]+)$", re.MULTILINE)
_BOOTSTRAP_STAGES = frozenset({
    "python_missing", "metadata_invalid", "uv_missing", "uv_sync", "venv_missing",
    "requirements_invalid", "requirements_venv", "requirements_sync", "wheelhouse", "locked_ruff", "private_overlay",
})

_MCP_VERIFY_REQUIREMENTS_FAILURE_PREFIX = "MCP_VERIFY_REQUIREMENTS_FAILURE="
_REQUIREMENTS_FAILURE_RE = re.compile(
    r"^(requirements(?:-dev|-test)?\.txt):(resolution|build|download|install|unknown)$"
)

# Installer output may contain private package names, URLs or build output.
# Keep only a bounded in-process tail and emit a fixed diagnostic enum. This
# is advisory evidence from installer text, never an authorization decision.
_REQUIREMENTS_BOOTSTRAP_SOURCE = r'''
import re
import subprocess
import sys

TAIL_BYTES = 8192
filename, interpreter, requirements = sys.argv[1:]
if filename not in {"requirements.txt", "requirements-dev.txt", "requirements-test.txt"}:
    sys.exit(1)

tail = b""
truncated = False
try:
    with subprocess.Popen(
        ["uv", "pip", "install", "--python", interpreter, "-r", requirements],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    ) as proc:
        assert proc.stdout is not None
        while chunk := proc.stdout.read(4096):
            combined = tail + chunk
            truncated = truncated or len(combined) > TAIL_BYTES
            tail = combined[-TAIL_BYTES:]
        rc = proc.wait()
except OSError:
    rc = 1

if rc == 0:
    sys.exit(0)

# Do not classify a partial first line after truncation. Multiple recognized
# categories or unrecognized wording are intentionally reported as unknown.
if truncated:
    tail = tail.partition(b"\n")[2]
patterns = {
    "resolution": r"No solution found when resolving dependencies(?:[: ]|$)",
    "build": r"Failed to build(?:[ :]|$)",
    "download": r"Failed to download(?:[ :]|$)",
    "install": r"Failed to install(?:[ :]|$)",
}
classes = {
    kind
    for kind, pattern in patterns.items()
    if re.search(r"^(?:error:[ \t]+|[ \t]*×[ \t]+)" + pattern,
                 tail.decode("utf-8", errors="replace"), re.MULTILINE)
}
kind = next(iter(classes)) if len(classes) == 1 else "unknown"
print("MCP_VERIFY_REQUIREMENTS_FAILURE=" + filename + ":" + kind)
sys.exit(1)
'''

# Candidate-controlled output may try to echo credentials; scrub common
# credential shapes in addition to the shared path/endpoint redaction.
_CREDENTIAL_VALUE_RE = re.compile(
    r"(?i)\b(?:authorization\s*[:=]\s*(?:basic|bearer)\s+"
    r"|(?:[a-z0-9_]*)(?:token|secret|password|passwd|api[_-]?key)\b\s*(?::=|=|:)\s*)"
    r"[^\s'\"{}]+"
)

# Verifier-owned machine receipt framing.  Check stdout/stderr never reaches
# the parser as raw lines: they are stored in files and only these encoded
# frames are emitted by the verifier after each check returns.
_RECEIPT_PREFIX = "MCP_CHECK_RECEIPT_V1:"
_RECEIPT_VERSION = 1
_RECEIPT_TAIL_CHARS = 1500
_MAX_FRAME_PAYLOAD_CHARS = 12_000
_RECEIPT_TOTAL_BASE_CHARS = 32_000
_RECEIPT_TOTAL_PER_CHECK_CHARS = 8_000
_MAX_DURATION_MS = 604_800_000
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_ALLOWED_RECEIPT_CWD = "."
_VERSION_PROBE_TOOLS = frozenset(
    {"python", "python3", "uv", "pytest", "ruff", "mypy", "git", "systemd-analyze"}
)

# In-container evidence builder embedded into the verifier script.  It runs
# only under the verifier's control after a check returns; it never executes
# candidate command semantics for provenance (static builtin classification
# plus trusted-PATH resolution only).
_FRAME_BUILDER_SOURCE = r'''
import base64
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys

PREFIX = "MCP_CHECK_RECEIPT_V1:"
TAIL_CHARS = 1500
VERSION_TOOLS = frozenset({"python", "python3", "uv", "pytest", "ruff", "mypy", "git", "systemd-analyze"})
ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
BUILTINS = frozenset({
    ".", ":", "[", "alias", "bg", "break", "builtin", "cd", "command",
    "continue", "echo", "eval", "exec", "exit", "export", "false", "fg",
    "getopts", "hash", "help", "history", "jobs", "kill", "let", "local",
    "logout", "printf", "pwd", "read", "readonly", "return", "set", "shift",
    "source", "test", "times", "trap", "true", "type", "ulimit", "umask",
    "unalias", "unset", "wait",
})
RESERVED = frozenset({
    "if", "then", "else", "elif", "fi", "case", "esac", "for", "while",
    "until", "do", "done", "in", "function", "select", "time", "{", "}",
    "!", "[[", "]]",
})


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def status_info(path):
    try:
        with open(path, "rb") as handle:
            data = handle.read()
    except OSError:
        data = b""
    fields = data.split(b"\0")
    if fields and fields[-1] == b"":
        fields.pop()
    entries = 0
    index = 0
    while index < len(fields):
        record = fields[index]
        status = record[:2].decode("ascii", "replace") if len(record) >= 2 else ""
        entries += 1
        index += 1
        if ("R" in status or "C" in status) and index < len(fields):
            index += 1
    return hashlib.sha256(data).hexdigest(), len(data), entries


def tail_text(path):
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except OSError:
        return ""
    text = raw.decode("utf-8", "replace")
    if len(text) > TAIL_CHARS:
        text = text[-TAIL_CHARS:]
    return text


def probe_version(path, trusted_path):
    try:
        proc = subprocess.run(
            [path, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            env={"PATH": trusted_path, "HOME": os.environ.get("HOME", "/tmp")},
        )
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    if proc.returncode != 0:
        return None
    text = (proc.stdout or "").strip() or (proc.stderr or "").strip()
    if not text:
        return None
    return text.splitlines()[0].strip()[:200]


def resolve_primary(command, trusted_path, repo, check_path):
    try:
        # POSIX subshell grouping is syntax, not part of an executable name.
        # shlex.split('(git status)') yields '(git', so a successful, valid
        # grouped check was previously misclassified as an unknown binary.
        lexer = shlex.shlex(command, posix=True, punctuation_chars="()")
        lexer.whitespace_split = True
        lexer.commenters = ""
        tokens = list(lexer)
    except ValueError:
        return {"kind": "unresolved", "reason": "unparseable_command"}
    index = 0
    while index < len(tokens) and (
        tokens[index] == "(" or ASSIGN_RE.match(tokens[index])
    ):
        index += 1
    if index >= len(tokens) or not tokens[index]:
        return {"kind": "unresolved", "reason": "empty_command"}
    name = tokens[index]
    if any(ch in name for ch in "\0\n\r"):
        return {"kind": "unresolved", "reason": "unsafe_command_name"}
    if name in BUILTINS:
        shell_path = shutil.which("sh", path=trusted_path) or shutil.which("sh") or "/bin/sh"
        shell_sha = ""
        if os.path.isfile(shell_path):
            shell_sha = sha256_file(shell_path)
        return {
            "kind": "builtin",
            "name": name,
            "class": "builtin",
            "shell_path": shell_path,
            "shell_sha256": shell_sha,
            "shell_identity": "verifier-sh",
        }
    if name in RESERVED:
        shell_path = shutil.which("sh", path=trusted_path) or shutil.which("sh") or "/bin/sh"
        shell_sha = ""
        if os.path.isfile(shell_path):
            shell_sha = sha256_file(shell_path)
        return {
            "kind": "builtin",
            "name": name,
            "class": "reserved_word",
            "shell_path": shell_path,
            "shell_sha256": shell_sha,
            "shell_identity": "verifier-sh",
        }
    resolved = shutil.which(name, path=check_path)
    if resolved is None and "/" in name:
        candidate = name if os.path.isabs(name) else os.path.join(repo, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            resolved = os.path.abspath(candidate)
    if resolved is None:
        return {"kind": "unresolved", "reason": "not_found_on_trusted_path"}
    basename = os.path.basename(resolved)
    info = {
        "kind": "external",
        "name": name,
        "basename": basename,
        "path": resolved,
        "sha256": sha256_file(resolved),
    }
    if basename in VERSION_TOOLS or re.fullmatch(r"python3\.[0-9]+", basename):
        version = probe_version(resolved, check_path)
        if version is not None:
            info["version"] = version
    return info


def main(argv):
    if len(argv) != 13:
        return 2
    (run_id, image, index_s, command, rc_s, before_p, after_p,
     t0_p, t1_p, out_p, err_p, repo) = argv[1:]
    try:
        index = int(index_s)
        rc = int(rc_s)
        with open(t0_p, "r", encoding="ascii") as handle:
            t0 = int(handle.read().strip())
        with open(t1_p, "r", encoding="ascii") as handle:
            t1 = int(handle.read().strip())
    except (OSError, ValueError):
        return 2
    duration = max(0, t1 - t0)
    before_sha, before_bytes, before_entries = status_info(before_p)
    after_sha, after_bytes, after_entries = status_info(after_p)
    trusted_path = os.environ.get("MCP_TRUSTED_PATH") or "/usr/local/bin:/usr/bin:/bin"
    check_path = os.environ.get("MCP_CHECK_PATH") or trusted_path
    payload = {
        "v": 1,
        "run_id": run_id,
        "verifier_image": image,
        "check_index": index,
        "command": command,
        "command_sha256": hashlib.sha256(command.encode("utf-8")).hexdigest(),
        "cwd": ".",
        "duration_ms": duration,
        "exit_code": rc,
        "stdout_tail": tail_text(out_p),
        "stderr_tail": tail_text(err_p),
        "primary_tool": resolve_primary(command, trusted_path, repo, check_path),
        "before_status_sha256": before_sha,
        "before_status_bytes": before_bytes,
        "before_status_entries": before_entries,
        "after_status_sha256": after_sha,
        "after_status_bytes": after_bytes,
        "after_status_entries": after_entries,
        "mutation_changed": before_sha != after_sha,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    encoded = base64.urlsafe_b64encode(raw.encode("utf-8")).rstrip(b"=").decode("ascii")
    sys.stdout.write(PREFIX + encoded + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
'''


def _q(value: str) -> str:
    return shlex.quote(value)


def _new_verifier_container_name() -> str:
    """Return a process-independent identity for one verifier execution."""
    return f"{_CONTAINER_NAME_PREFIX}-{secrets.token_hex(12)}"


def sanitize_verifier_output_tail(text: str) -> str:
    """Return a bounded, redacted tail of candidate-verifier output.

    The output is candidate-controlled, so it is never echoed verbatim.  It is
    capped in bytes at the source and again in characters here, and passed
    through the shared gateway redaction policy (internal paths, API endpoints)
    plus credential-shape scrubbing before it can be surfaced.
    """
    raw = str(text or "")
    if not raw:
        return ""
    redacted, _was_redacted = _redact_error_message(raw)
    redacted = _CREDENTIAL_VALUE_RE.sub("[REDACTED]", redacted)
    lines = [line for line in redacted.strip().splitlines() if line.strip()]
    if not lines:
        return ""
    return "\n".join(lines)[-_DETAIL_OUTPUT_CHARS:]


def _encode_receipt_frame(payload: dict[str, Any]) -> str:
    """Encode one verifier-owned receipt frame as ``PREFIX + urlsafe-b64(JSON)``.

    The payload is the machine readable per-check receipt.  It is opaque to
    candidate output because check stdout/stderr is collected into files and
    only the verifier emits frames after the check returns; the host parser
    additionally binds every frame to the per-run ``run_id``.
    """
    raw = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    encoded = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
    return f"{_RECEIPT_PREFIX}{encoded}"


def _decode_receipt_frame(line: str) -> dict[str, Any]:
    payload_b64 = line[len(_RECEIPT_PREFIX) :]
    if not payload_b64 or len(payload_b64) > _MAX_FRAME_PAYLOAD_CHARS:
        raise _receipt_failure("verifier receipt frame is malformed")
    padding = "=" * (-len(payload_b64) % 4)
    try:
        raw = base64.urlsafe_b64decode(payload_b64 + padding)
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise _receipt_failure("verifier receipt frame is malformed") from exc
    if not isinstance(payload, dict):
        raise _receipt_failure("verifier receipt frame is malformed")
    return payload


def _receipt_failure(
    message: str,
    *,
    code: str = "VERIFIER_RECEIPT_INVALID",
) -> CandidateVerificationError:
    """Fail closed on untrustworthy receipt evidence."""
    return CandidateVerificationError(
        message,
        code=code,
        phase="receipt_validation",
        retryable=False,
        details={"phase": "receipt_validation", "mutation_occurred": False},
    )


def _max_total_receipt_chars(check_count: int) -> int:
    return _RECEIPT_TOTAL_BASE_CHARS + _RECEIPT_TOTAL_PER_CHECK_CHARS * max(
        1, int(check_count)
    )


def _bounded_tail(value: str) -> str:
    text = str(value or "")
    if len(text) > _RECEIPT_TAIL_CHARS:
        text = text[-_RECEIPT_TAIL_CHARS:]
    return sanitize_verifier_output_tail(text)


def _validated_provenance(primary_tool: Any, *, check_index: int, exit_code: int | None = None) -> None:
    if not isinstance(primary_tool, dict):
        raise _receipt_failure("verifier receipt provenance is malformed")
    kind = primary_tool.get("kind")
    if kind == "builtin":
        if not isinstance(primary_tool.get("name"), str) or not primary_tool["name"]:
            raise _receipt_failure("verifier receipt builtin provenance is malformed")
        shell_sha = primary_tool.get("shell_sha256")
        if isinstance(shell_sha, str) and shell_sha and not _SHA256_HEX_RE.fullmatch(shell_sha):
            raise _receipt_failure("verifier receipt builtin provenance is malformed")
        if not isinstance(primary_tool.get("shell_path"), str) or not primary_tool["shell_path"]:
            raise _receipt_failure("verifier receipt builtin provenance is malformed")
        if not isinstance(primary_tool.get("shell_identity"), str):
            raise _receipt_failure("verifier receipt builtin provenance is malformed")
        return
    if kind == "external":
        for key in ("name", "basename", "path", "sha256"):
            if not isinstance(primary_tool.get(key), str) or not primary_tool[key]:
                raise _receipt_failure("verifier receipt external provenance is malformed")
        if not _SHA256_HEX_RE.fullmatch(primary_tool["sha256"]):
            raise _receipt_failure("verifier receipt external provenance is malformed")
        version = primary_tool.get("version")
        if version is not None and not isinstance(version, str):
            raise _receipt_failure("verifier receipt external provenance is malformed")
        return
    # A missing executable is valid NEGATIVE evidence only for shell exit 127.
    # It must never make an unresolved check look successfully verified, and
    # unexpected untrusted fields must not enter an error or success receipt.
    if (
        kind == "unresolved"
        and exit_code == 127
        and primary_tool == {"kind": "unresolved", "reason": "not_found_on_trusted_path"}
    ):
        return
    # Receipt fields are untrusted check evidence. Expose only a fixed
    # classifier reason and the position, never candidate command text,
    # arbitrary primary_tool attributes, or paths that could leak secrets.
    reason = primary_tool.get("reason") if kind == "unresolved" else None
    allowed_reasons = {
        "not_found_on_trusted_path",
        "unparseable_command",
        "empty_command",
        "unsafe_command_name",
    }
    safe_reason = (
        reason if isinstance(reason, str) and reason in allowed_reasons else "unclassified"
    )
    raise CandidateVerificationError(
        "unresolved or unsafe primary tool provenance in verifier receipt",
        code="VERIFIER_PROVENANCE_UNRESOLVED",
        phase="receipt_validation",
        retryable=False,
        details={
            "phase": "receipt_validation",
            "mutation_occurred": False,
            "check_index": check_index,
            "provenance_reason": safe_reason,
        },
    )


def _validated_receipt_check(
    payload: dict[str, Any],
    *,
    run_id: str,
    verifier_image: str,
    expected_index: int,
    expected_command: str,
) -> dict[str, Any]:
    if payload.get("v") != _RECEIPT_VERSION:
        raise _receipt_failure("verifier receipt frame has an unknown version")
    if payload.get("run_id") != run_id:
        raise _receipt_failure("verifier receipt frame is not bound to this run")
    if payload.get("verifier_image") != verifier_image:
        raise _receipt_failure("verifier receipt frame has a mismatched verifier image")
    if payload.get("cwd") != _ALLOWED_RECEIPT_CWD:
        raise _receipt_failure("verifier receipt frame has an unexpected cwd")
    if payload.get("command") != expected_command:
        raise _receipt_failure("verifier receipt frame has a mismatched command")
    command_sha = payload.get("command_sha256")
    if (
        not isinstance(command_sha, str)
        or not _SHA256_HEX_RE.fullmatch(command_sha)
        or command_sha != hashlib.sha256(expected_command.encode("utf-8")).hexdigest()
    ):
        raise _receipt_failure("verifier receipt frame has a mismatched command hash")
    check_index = payload.get("check_index")
    if not isinstance(check_index, int) or isinstance(check_index, bool):
        raise _receipt_failure("verifier receipt frame has an invalid check index")
    if check_index != expected_index:
        raise _receipt_failure("verifier receipt frames are missing, duplicated, or out of order")
    duration = payload.get("duration_ms")
    if (
        not isinstance(duration, int)
        or isinstance(duration, bool)
        or duration < 0
        or duration > _MAX_DURATION_MS
    ):
        raise _receipt_failure("verifier receipt frame has an invalid duration")
    exit_code = payload.get("exit_code")
    if not isinstance(exit_code, int) or isinstance(exit_code, bool):
        raise _receipt_failure("verifier receipt frame has an invalid exit code")
    for key in ("before_status_sha256", "after_status_sha256"):
        value = payload.get(key)
        if not isinstance(value, str) or not _SHA256_HEX_RE.fullmatch(value):
            raise _receipt_failure(f"verifier receipt frame has an invalid {key}")
    for key in (
        "before_status_bytes",
        "before_status_entries",
        "after_status_bytes",
        "after_status_entries",
    ):
        value = payload.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise _receipt_failure(f"verifier receipt frame has an invalid {key}")
    mutation_changed = payload.get("mutation_changed")
    if not isinstance(mutation_changed, bool):
        raise _receipt_failure("verifier receipt frame has an invalid mutation marker")
    if (
        mutation_changed
        != (payload["before_status_sha256"] != payload["after_status_sha256"])
    ):
        raise _receipt_failure("verifier receipt frame has inconsistent mutation evidence")
    _validated_provenance(
        payload.get("primary_tool"), check_index=check_index, exit_code=exit_code
    )
    receipt = {
        "check_index": check_index,
        "command": payload["command"],
        "command_sha256": command_sha,
        "cwd": _ALLOWED_RECEIPT_CWD,
        "duration_ms": duration,
        "exit_code": exit_code,
        "stdout_tail": _bounded_tail(str(payload.get("stdout_tail") or "")),
        "stderr_tail": _bounded_tail(str(payload.get("stderr_tail") or "")),
        "verifier_image": verifier_image,
        "primary_tool": payload["primary_tool"],
        "before_status_sha256": payload["before_status_sha256"],
        "before_status_bytes": payload["before_status_bytes"],
        "before_status_entries": payload["before_status_entries"],
        "after_status_sha256": payload["after_status_sha256"],
        "after_status_bytes": payload["after_status_bytes"],
        "after_status_entries": payload["after_status_entries"],
        "mutation_changed": mutation_changed,
    }
    # Derive only a fixed module name from the validated frame BEFORE path
    # redaction loses interpreter identity. Never accept a supplied marker.
    missing_module = _missing_python_check_module(payload)
    if missing_module is not None:
        receipt["missing_python_check_module"] = missing_module
    return receipt


def _parse_check_receipts(
    stdout: str,
    *,
    run_id: str,
    verifier_image: str,
    required_checks: list[str],
    failed_check_prefix: bool = False,
) -> list[dict[str, Any]]:
    """Parse and strictly validate the verifier's per-check receipt frames.

    Any missing, duplicated, malformed, out-of-order, or spoofed frame fails
    closed rather than yielding partial trust.
    """
    text = str(stdout or "")
    total = 0
    payloads: list[dict[str, Any]] = []
    for line in text.splitlines():
        if not line.startswith(_RECEIPT_PREFIX):
            continue
        total += len(line)
        if total > _max_total_receipt_chars(len(required_checks)):
            raise _receipt_failure("verifier receipt evidence exceeds its bound")
        payloads.append(_decode_receipt_frame(line))
    if failed_check_prefix:
        if not 1 <= len(payloads) <= len(required_checks):
            raise _receipt_failure("verifier failure receipt frame count is invalid")
        commands = required_checks[:len(payloads)]
    else:
        if len(payloads) != len(required_checks):
            raise _receipt_failure("verifier receipt frame count does not match required checks")
        commands = required_checks
    receipts = [
        _validated_receipt_check(
            payload,
            run_id=run_id,
            verifier_image=verifier_image,
            expected_index=index,
            expected_command=command,
        )
        for index, (payload, command) in enumerate(zip(payloads, commands, strict=True))
    ]
    if failed_check_prefix:
        # Exit 83 stops immediately at the first failed check. Only the exact
        # executed prefix, ending in one failure, is evidence of that failure.
        last = receipts[-1]
        if (
            any(item["exit_code"] != 0 for item in receipts[:-1])
            or last["exit_code"] == 0
            or _MCP_VERIFY_CHECK_RE.findall(text) != [str(last["check_index"])]
            or _MCP_VERIFY_EXIT_RE.findall(text) != [str(last["exit_code"])]
        ):
            raise _receipt_failure("verifier failure receipt sequence is inconsistent")
    return receipts


def _try_validated_evidence(
    stdout: str,
    *,
    run_id: str,
    verifier_image: str,
    required_checks: list[str],
    failed_check_prefix: bool = False,
) -> list[dict[str, Any]] | None:
    """Best-effort validated evidence for failure details; None when untrustworthy."""
    try:
        return _parse_check_receipts(
            stdout,
            run_id=run_id,
            verifier_image=verifier_image,
            required_checks=required_checks,
            failed_check_prefix=failed_check_prefix,
        )
    except CandidateVerificationError:
        return None


def _missing_python_check_module(receipt: dict[str, Any]) -> str | None:
    """Refine a failed check's diagnostic, never authorize delivery.

    Only direct, simple Python module invocations with matching interpreter
    provenance and the exact launcher diagnostic qualify. Receipt output is
    still candidate-controlled; this is not a trusted capability probe.
    """
    if receipt.get("exit_code") != 1 or receipt.get("stdout_tail"):
        return None
    command = receipt.get("command")
    primary = receipt.get("primary_tool")
    if not isinstance(command, str) or not isinstance(primary, dict):
        return None
    # Do not interpret shell constructs, environment assignments, wrappers,
    # substitutions, or compound commands as direct Python execution.
    match = re.fullmatch(
        r"([A-Za-z0-9_./-]+) -m (pytest|ruff|mypy)(?: [A-Za-z0-9_./:=,+-]+)*",
        command,
    )
    if match is None:
        return None
    interpreter, module = match.groups()
    basename = Path(interpreter).name
    path = primary.get("path")
    if (
        not re.fullmatch(r"python(?:3(?:\.[0-9]+)?)?", basename)
        or primary.get("kind") != "external"
        or primary.get("name") != interpreter
        or primary.get("basename") != basename
        or not isinstance(path, str)
        or not Path(path).is_absolute()
        or Path(path).name != basename
        or ("/" in interpreter and path != interpreter)
    ):
        return None
    # Match before redaction, which could collapse distinct paths into
    # the same placeholder. No raw path or diagnostic is exported here.
    stderr = receipt.get("stderr_tail")
    if not isinstance(stderr, str) or stderr.rstrip("\r\n") != f"{path}: No module named {module}":
        return None
    return module


# This exact static check is an OS-tool contract, not a Python entry point.
# Do not reinterpret shell syntax, flags, globs or arbitrary executable names.
_SYSTEMD_STATIC_PREFIX = "systemd-analyze --generators=no --man=no --recursive-errors=no verify "
_SYSTEMD_UNIT_SEGMENT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.@-]*")
_TOOL_PREFLIGHT_PREFIX = "MCP_VERIFY_TOOL_PREFLIGHT_V1:"


def _is_static_systemd_check(command: str) -> bool:
    if not command.startswith(_SYSTEMD_STATIC_PREFIX) or len(command) > 4096:
        return False
    paths = command[len(_SYSTEMD_STATIC_PREFIX):].split(" ")
    return 1 <= len(paths) <= 32 and all(
        path.endswith((".timer", ".service"))
        and all(_SYSTEMD_UNIT_SEGMENT.fullmatch(part) for part in path.split("/"))
        for path in paths
    )


def _static_tool_preflight_frame(run_id: str, image: str, index: int, command: str) -> str:
    image_sha = hashlib.sha256(image.encode("utf-8")).hexdigest()
    command_sha = hashlib.sha256(command.encode("utf-8")).hexdigest()
    return f"{_TOOL_PREFLIGHT_PREFIX}{run_id}:{image_sha}:{index}:{command_sha}"


def _static_tool_preflight_failure(
    checks: list[str], stdout: str, *, run_id: str | None, verifier_image: str | None,
) -> CandidateVerificationError:
    # Negative evidence only: no executed check, no synthetic success receipt.
    if run_id is not None and verifier_image is not None:
        for index, command in enumerate(checks):
            if not _is_static_systemd_check(command):
                continue
            if stdout == _static_tool_preflight_frame(run_id, verifier_image, index, command) + "\n":
                return CandidateVerificationError(
                    "required systemd-analyze executable unavailable on verifier image PATH",
                    code="VERIFIER_TOOL_UNAVAILABLE",
                    phase="verifier_env",
                    retryable=False,
                    details={
                        "phase": "verifier_env", "execution_plane": "isolated_candidate_verifier",
                        "provenance_reason": "not_found_on_image_path_before_bootstrap",
                        "missing_tool": "systemd-analyze", "check_index": index,
                        "failed_check": command, "checks_executed": 0,
                        "dependency_bootstrap_started": False, "mutation_occurred": False,
                    },
                )
            # One OS tool probe is shared by all identical contracts.
            break
    return _receipt_failure(
        "verifier static-tool preflight evidence is invalid",
        code="VERIFIER_EVIDENCE_UNAVAILABLE",
    )


def _structured_verifier_failure(
    exit_code: int,
    checks: list[str],
    stdout: str,
    stderr: str,
    *,
    run_id: str | None = None,
    verifier_image: str | None = None,
) -> CandidateVerificationError:
    """Build a structured CandidateVerificationError from a nonzero verifier exit.

    Only the failed-check command (operator-supplied via ``required_checks``),
    the phase and a bounded, redacted output tail are surfaced -- never the raw
    remote or any unredacted verifier output.
    """
    details: dict[str, Any] = {
        "phase": "required_checks",
        "exit_code": int(exit_code),
        "mutation_occurred": False,
    }
    if exit_code == 87:
        return _static_tool_preflight_failure(
            checks, stdout, run_id=run_id, verifier_image=verifier_image,
        )
    if exit_code == 82:
        details["phase"] = "verifier_env"
        # Bootstrap logs are not check receipts. Never expose their raw text,
        # even through the general redacted output-tail diagnostic.
        lines = str(stdout or "").splitlines()
        stage_lines = [line for line in lines if line.startswith("MCP_VERIFY_ENV_STAGE=")]
        if len(stage_lines) == 1:
            match = _MCP_VERIFY_ENV_STAGE_RE.fullmatch(stage_lines[0])
            if match and match.group(1) in _BOOTSTRAP_STAGES:
                stage = match.group(1)
                details["bootstrap_stage"] = stage
                if stage == "requirements_sync":
                    failures = [
                        line.removeprefix(_MCP_VERIFY_REQUIREMENTS_FAILURE_PREFIX)
                        for line in lines
                        if line.startswith(_MCP_VERIFY_REQUIREMENTS_FAILURE_PREFIX)
                    ]
                    if len(failures) == 1:
                        failure = _REQUIREMENTS_FAILURE_RE.fullmatch(failures[0])
                        if failure:
                            details["requirements_file"] = failure.group(1)
                            details["bootstrap_failure_class"] = failure.group(2)
        return CandidateVerificationError(
            f"candidate dependency bootstrap failed before required checks "
            f"(exit code {exit_code})",
            code="VERIFIER_ENV_UNAVAILABLE",
            phase="verifier_env",
            retryable=True,
            details=details,
        )

    check_match = _MCP_VERIFY_CHECK_RE.search(str(stdout or ""))
    if check_match:
        try:
            idx = int(check_match.group(1))
            if 0 <= idx < len(checks):
                details["check_index"] = idx
                details["failed_check"] = checks[idx]
        except (TypeError, ValueError):
            pass
    exit_match = _MCP_VERIFY_EXIT_RE.search(str(stdout or ""))
    if exit_match:
        try:
            details["check_exit_code"] = int(exit_match.group(1))
        except (TypeError, ValueError):
            pass
    tail = sanitize_verifier_output_tail(f"{stdout or ''}\n{stderr or ''}")

    evidence: list[dict[str, Any]] = []
    if run_id is not None and verifier_image is not None:
        parsed = _try_validated_evidence(
            stdout,
            run_id=run_id,
            verifier_image=verifier_image,
            required_checks=checks,
            failed_check_prefix=exit_code == 83,
        )
        if parsed is not None:
            evidence = parsed
            legacy_index = details.get("check_index")
            failed_receipt: dict[str, Any] | None = None
            if isinstance(legacy_index, int) and 0 <= legacy_index < len(parsed):
                failed_receipt = parsed[legacy_index]
            else:
                nonzero = [item for item in parsed if item["exit_code"] != 0]
                failed_receipt = nonzero[-1] if nonzero else None
            if failed_receipt is not None:
                details["check_index"] = failed_receipt["check_index"]
                if 0 <= failed_receipt["check_index"] < len(checks):
                    details["failed_check"] = checks[failed_receipt["check_index"]]
                details["check_exit_code"] = failed_receipt["exit_code"]
                details["failed_receipt"] = failed_receipt
                frame_tail = sanitize_verifier_output_tail(
                    f"{failed_receipt['stdout_tail']}\n{failed_receipt['stderr_tail']}"
                )
                if frame_tail:
                    tail = frame_tail
    if evidence:
        details["check_evidence"] = evidence
        if "failed_receipt" not in details and isinstance(
            details.get("check_index"), int
        ):
            index = int(details["check_index"])
            if 0 <= index < len(evidence):
                details["failed_receipt"] = evidence[index]
    if tail:
        details["output_tail"] = tail

    if exit_code == 86:
        details["phase"] = "receipt_validation"
        return CandidateVerificationError(
            "candidate verifier could not collect check evidence",
            code="VERIFIER_EVIDENCE_UNAVAILABLE",
            phase="receipt_validation",
            retryable=True,
            details=details,
        )

    if exit_code == 83:
        failed_receipt = details.get("failed_receipt")
        missing_module = (
            failed_receipt.get("missing_python_check_module")
            if isinstance(failed_receipt, dict) else None
        )
        if missing_module is not None:
            details["phase"] = "verifier_env"
            details["execution_plane"] = "isolated_candidate_verifier"
            details["provenance_reason"] = "python_module_missing"
            details["missing_module"] = missing_module
            return CandidateVerificationError(
                "required Python check module is missing from selected verifier interpreter",
                code="VERIFIER_TOOL_UNAVAILABLE",
                phase="verifier_env",
                retryable=False,
                details=details,
            )
        if (
            isinstance(failed_receipt, dict)
            and failed_receipt.get("exit_code") == 127
            and failed_receipt.get("primary_tool")
            == {"kind": "unresolved", "reason": "not_found_on_trusted_path"}
        ):
            details["phase"] = "verifier_env"
            details["execution_plane"] = "isolated_candidate_verifier"
            details["provenance_reason"] = "not_found_on_trusted_path"
            return CandidateVerificationError(
                "required check executable is missing from isolated verifier image",
                code="VERIFIER_TOOL_UNAVAILABLE",
                phase="verifier_env",
                retryable=False,
                details=details,
            )
        details["phase"] = "candidate_check"
        return CandidateVerificationError(
            f"a required verification check failed with exit code {exit_code}",
            code="CANDIDATE_CHECK_FAILED",
            phase="candidate_check",
            retryable=False,
            details=details,
        )
    if exit_code == 81:
        details["phase"] = "candidate_checkout"
        return CandidateVerificationError(
            "candidate could not be checked out at the expected head "
            f"(exit code {exit_code})",
            code="CANDIDATE_SOURCE_UNAVAILABLE",
            phase="candidate_checkout",
            retryable=False,
            details=details,
        )
    if exit_code == 80:
        details["phase"] = "verifier_bootstrap"
        return CandidateVerificationError(
            f"candidate verifier could not materialize its disposable environment "
            f"(exit code {exit_code})",
            code="VERIFIER_BOOTSTRAP_FAILED",
            phase="verifier_bootstrap",
            retryable=True,
            details=details,
        )
    details["phase"] = "verifier_bootstrap"
    return CandidateVerificationError(
        f"isolated candidate verification failed with exit code {exit_code}",
        code="VERIFIER_BOOTSTRAP_FAILED",
        phase="verifier_bootstrap",
        retryable=True,
        details=details,
    )


# Only an operator-selected immutable image may offer the optional fixed
# helper. It is not selected by candidate code or a required-check command.
_WHEELHOUSE_HELPER = "/opt/mcp-wheelhouse-qualifier/examples/mcp_server/verifier_editable_image.py"
_WHEELHOUSE_ARTIFACT = "/opt/mcp-verifier/wheelhouse"
_PRIVATE_OVERLAY_ARTIFACT = "/opt/mcp-verifier/installed-runtime"
_WHEELHOUSE_COMMAND = "/usr/bin/python3 -I -S -B -c " + shlex.quote(
    "import sys; sys.path.insert(0, '/opt/mcp-wheelhouse-qualifier'); "
    "from examples.mcp_server.verifier_editable_image import candidate_bootstrap_main; "
    "raise SystemExit(candidate_bootstrap_main(sys.argv[1:]))"
)
_WHEELHOUSE_CHECK = re.compile(
    r"(?:uv run (?:--frozen )?--extra dev )?(?:pytest|mypy|ruff check)"
    r"(?: [A-Za-z0-9_./:=,+-]+)*\Z"
)


_LOCKED_RUFF_HELPER = "/usr/local/libexec/mcp-verifier/locked-ruff-admission.py"
_LOCKED_RUFF_COMMAND = "/usr/bin/python3 -I -S -B " + shlex.quote(_LOCKED_RUFF_HELPER)
_LOCKED_RUFF_BIN_DIR = "/usr/bin"
_LOCKED_RUFF_CHECK = re.compile(r"ruff check(?: [A-Za-z0-9_.][A-Za-z0-9_./-]*)*\Z")


def _locked_ruff_checks_compatible(image: str, checks: list[str]) -> bool:
    # Only literal, lint-only invocations. Mixed checks and any options retain
    # their original dependency bootstrap; never reinterpret shell syntax.
    return bool(
        re.fullmatch(r"(?:[A-Za-z0-9_./:-]+@)?sha256:[0-9a-f]{64}", image)
        and checks
        and all(_LOCKED_RUFF_CHECK.fullmatch(check)
                and all(".." not in path.split("/") for path in check.split()[2:])
                for check in checks)
    )


def _wheelhouse_checks_compatible(image: str, checks: list[str]) -> bool:
    # Preserve the old sync for other extras, compound shell commands,
    # arbitrary executables, and mutable image references.
    return bool(
        re.fullmatch(r"(?:[A-Za-z0-9_./:-]+@)?sha256:[0-9a-f]{64}", image)
        and checks and all(_WHEELHOUSE_CHECK.fullmatch(check) for check in checks)
    )


def _private_overlay_checks_compatible(image: str, checks: list[str]) -> bool:
    # First admission scope is the actual qualified Gateway source subset.
    # Other tools and unqualified tests may depend on additional installed
    # console scripts, so preserve the existing full environment for them.
    if not _wheelhouse_checks_compatible(image, checks):
        return False
    for check in checks:
        args = check.split(" ")
        if args[:4] == ["uv", "run", "--extra", "dev"]:
            args = args[4:]
        elif args[:5] == ["uv", "run", "--frozen", "--extra", "dev"]:
            args = args[5:]
        if not args:
            return False
        tool, *args = args
        if tool == "pytest":
            targets = {"tests/test_build_info.py", "tests/test_circuit_breaker.py"}
            options = {"-q", "-v", "-vv", "-x"}
        elif tool == "mypy":
            targets = {"app/build_info.py", "app/circuit_breaker.py"}
            options = {"--no-incremental"}
        else:
            return False
        selected = set()
        while args:
            arg = args.pop(0)
            if tool == "pytest" and arg == "-p" and args and args[0] == "no:cacheprovider":
                args.pop(0)
            elif arg in targets:
                selected.add(arg)
            elif arg not in options:
                return False
        if not selected:
            return False
    return True


def build_candidate_verifier_script(
    *,
    staging_root: Path,
    expected_sha: str,
    required_checks: list[str],
    run_id: str | None = None,
    verifier_image: str = "",
    source_bundle: bool = False,
    overlay_base_image: str = "",
) -> str:
    """Build a fail-closed verifier script that never writes candidate storage.

    The script emits one verifier-owned receipt frame per check, plus the legacy
    ``MCP_VERIFY_EXIT``/``MCP_VERIFY_CHECK`` markers on failure.  ``run_id``
    binds every frame to this specific execution so a check that somehow
    reaches the parser's stdout still cannot forge a valid receipt.
    """
    # The host-side staging path is deliberately not embedded in the script.
    # Docker mounts only that exact volume subpath at this fixed location, so
    # candidate-controlled checks cannot traverse sibling task receipts or
    # staging repositories in the candidate store.
    receipt_run_id = run_id or secrets.token_hex(16)
    # Only the trusted external-workspace materializer selects bundle mode.
    # Direct candidate verification continues to clone the existing repository.
    source = _CONTAINER_SOURCE + "/source.bundle" if source_bundle else _CONTAINER_SOURCE
    locked_ruff_bootstrap = []
    if _locked_ruff_checks_compatible(verifier_image, required_checks):
        locked_ruff_bootstrap = [
            f'    if [ -f {_q(_LOCKED_RUFF_HELPER)} ] && [ ! -L {_q(_LOCKED_RUFF_HELPER)} ]; then',
            f'      {_LOCKED_RUFF_COMMAND} --dev-only "$VERIFY_ROOT/repo" >/dev/null 2>&1',
            '      LOCKED_RUFF_RC=$?',
            '      case "$LOCKED_RUFF_RC" in',
            '        0) LOCKED_RUFF_USED=1 ;;',
            '        3) ;;',
            '        *) echo MCP_VERIFY_ENV_STAGE=locked_ruff; exit 82 ;;',
            '      esac',
            f'    elif [ -e {_q(_LOCKED_RUFF_HELPER)} ] || [ -L {_q(_LOCKED_RUFF_HELPER)} ]; then',
            '      echo MCP_VERIFY_ENV_STAGE=locked_ruff; exit 82',
            '    fi',
        ]
    wheelhouse_bootstrap = []
    if _wheelhouse_checks_compatible(verifier_image, required_checks):
        wheelhouse_bootstrap = [
            f'    if [ -f {_q(_WHEELHOUSE_HELPER)} ]; then',
            f'      {_WHEELHOUSE_COMMAND} "$VERIFY_ROOT/repo" >/dev/null 2>&1',
            '      WHEELHOUSE_RC=$?',
            '      case "$WHEELHOUSE_RC" in',
            '        0) WHEELHOUSE_USED=1; export UV_NO_SYNC=1 UV_OFFLINE=1 UV_NO_CACHE=1 UV_NO_CONFIG=1 UV_PYTHON_DOWNLOADS=never ;;',
            '        3) ;;',
            '        *) echo MCP_VERIFY_ENV_STAGE=wheelhouse; exit 82 ;;',
            '      esac',
            f'    elif [ -e {_q(_WHEELHOUSE_ARTIFACT)} ] || [ -L {_q(_WHEELHOUSE_ARTIFACT)} ]; then',
            '      echo MCP_VERIFY_ENV_STAGE=wheelhouse; exit 82',
            '    fi',
        ]
    if _private_overlay_checks_compatible(verifier_image, required_checks):
        # The operator-selected immutable image opts in by containing the
        # installed artifact. An old image without it retains its behavior.
        wheelhouse_bootstrap = [
            f'    if [ -e {_q(_PRIVATE_OVERLAY_ARTIFACT)} ] || [ -L {_q(_PRIVATE_OVERLAY_ARTIFACT)} ]; then',
            '      WHEELHOUSE_MODE=private_overlay',
            f'      [ -d {_q(_PRIVATE_OVERLAY_ARTIFACT)} ] && [ ! -L {_q(_PRIVATE_OVERLAY_ARTIFACT)} ] && [ -f {_q(_WHEELHOUSE_HELPER)} ] && [ ! -L {_q(_WHEELHOUSE_HELPER)} ] || {{ echo MCP_VERIFY_ENV_STAGE=private_overlay; exit 82; }}',
            f'      {_WHEELHOUSE_COMMAND} --private-overlay "$VERIFY_ROOT/repo" >/dev/null 2>&1',
            '      OVERLAY_RC=$?',
            '      case "$OVERLAY_RC" in',
            '        0) WHEELHOUSE_USED=1; export UV_NO_SYNC=1 UV_OFFLINE=1 UV_NO_CACHE=1 UV_NO_CONFIG=1 UV_PYTHON_DOWNLOADS=never ;;',
            '        3) ;;',
            '        *) echo MCP_VERIFY_ENV_STAGE=private_overlay; exit 82 ;;',
            '      esac',
            '    else',
            *wheelhouse_bootstrap,
            '    fi',
        ]
    overlay_preflight = []
    if overlay_base_image:
        if (not _private_overlay_checks_compatible(verifier_image, required_checks)
                or not _pinned_image_reference(overlay_base_image)):
            raise ValueError("invalid private overlay selection")
        # Validate the selected image before looking at candidate-controlled
        # metadata, including on a graph miss or non-Python project.
        overlay_preflight = [
            f'[ -d {_q(_PRIVATE_OVERLAY_ARTIFACT)} ] && [ ! -L {_q(_PRIVATE_OVERLAY_ARTIFACT)} ] && [ -f {_q(_WHEELHOUSE_HELPER)} ] && [ ! -L {_q(_WHEELHOUSE_HELPER)} ] || {{ echo MCP_VERIFY_ENV_STAGE=private_overlay; exit 82; }}',
            f'{_WHEELHOUSE_COMMAND} --verify-overlay-base {_q(overlay_base_image)} >/dev/null 2>&1 || {{ echo MCP_VERIFY_ENV_STAGE=private_overlay; exit 82; }}',
        ]
    static_tool_preflight: list[str] = []
    for index, check in enumerate(required_checks):
        if _is_static_systemd_check(check):
            frame = _q(_static_tool_preflight_frame(receipt_run_id, verifier_image, index, check))
            static_tool_preflight = [
                'SYSTEMD_TOOL=$(PATH="$MCP_TRUSTED_PATH" command -v systemd-analyze 2>/dev/null) || SYSTEMD_TOOL=',
                'case "$SYSTEMD_TOOL" in /*) ;; *) SYSTEMD_TOOL= ;; esac',
                f'[ -n "$SYSTEMD_TOOL" ] && [ -f "$SYSTEMD_TOOL" ] && [ -x "$SYSTEMD_TOOL" ] || {{ printf "%s\\n" {frame}; exit 87; }}',
            ]
            break
    lines = [
        "set -u",
        f"SOURCE={_q(source)}",
        f"EXPECTED={_q(expected_sha)}",
        f"RUN_ID={_q(receipt_run_id)}",
        f"IMAGE={_q(verifier_image)}",
        'MCP_TRUSTED_PATH=${PATH:-/usr/local/bin:/usr/bin:/bin}',
        'export MCP_TRUSTED_PATH',
        'MCP_CHECK_PATH=$MCP_TRUSTED_PATH',
        'export MCP_CHECK_PATH',
        *static_tool_preflight,
        *overlay_preflight,
        'VERIFY_ROOT=$(mktemp -d /tmp/mcp-candidate-verify.XXXXXX) || exit 80',
        'cleanup() { chmod -R u+w "$VERIFY_ROOT" 2>/dev/null || true; rm -rf "$VERIFY_ROOT"; }',
        "trap cleanup EXIT",
        "trap 'exit 85' HUP INT TERM",
        'export HOME="$VERIFY_ROOT/home"',
        'export XDG_CACHE_HOME="$VERIFY_ROOT/cache"',
        'export XDG_DATA_HOME="$VERIFY_ROOT/data"',
        # Gradle uses JVM user.home rather than the shell HOME by default.
        # Override inherited cache paths; the root filesystem is read-only.
        'export GRADLE_USER_HOME="$HOME/.gradle"',
        # Android tooling and AGP metrics also need writable user state.
        # JAVA_TOOL_OPTIONS reaches child JVMs, including Gradle daemons.
        'export ANDROID_USER_HOME="$HOME/.android"',
        'export JAVA_TOOL_OPTIONS="${JAVA_TOOL_OPTIONS:+$JAVA_TOOL_OPTIONS }-Duser.home=$HOME"',
        'mkdir -p "$HOME" "$XDG_CACHE_HOME" "$XDG_DATA_HOME" "$GRADLE_USER_HOME" "$ANDROID_USER_HOME" || exit 80',
        "cat >\"$VERIFY_ROOT/frame_builder.py\" <<'MCP_FRAME_BUILDER_EOF'",
        *_FRAME_BUILDER_SOURCE.splitlines(),
        "MCP_FRAME_BUILDER_EOF",
        'git clone --no-hardlinks --no-checkout "$SOURCE" "$VERIFY_ROOT/repo" >/dev/null 2>&1 || exit 81',
        'git -C "$VERIFY_ROOT/repo" checkout --detach --quiet "$EXPECTED" >/dev/null 2>&1 || exit 81',
        'ACTUAL=$(git -C "$VERIFY_ROOT/repo" rev-parse HEAD 2>/dev/null || true)',
        '[ "$ACTUAL" = "$EXPECTED" ] || exit 81',
        f"CHECKS_PRESENT={'1' if required_checks else '0'}",
        'command -v python3 >/dev/null 2>&1 || { echo MCP_VERIFY_ENV_STAGE=python_missing; exit 82; }',
        'if [ "$CHECKS_PRESENT" = "1" ] && [ -f "$VERIFY_ROOT/repo/uv.lock" ] && [ -f "$VERIFY_ROOT/repo/pyproject.toml" ]; then',
        "  DEV_EXTRA=$(cd \"$VERIFY_ROOT/repo\" && env -u PYTHONPATH -u PYTHONHOME -u VIRTUAL_ENV python3 -c 'import tomllib; data=tomllib.load(open(\"pyproject.toml\", \"rb\")); print(\"1\" if \"dev\" in data.get(\"project\", {}).get(\"optional-dependencies\", {}) else \"0\")' 2>/dev/null) || { echo MCP_VERIFY_ENV_STAGE=metadata_invalid; exit 82; }",
        '  if [ "$DEV_EXTRA" = "1" ]; then',
        '    command -v uv >/dev/null 2>&1 || { echo MCP_VERIFY_ENV_STAGE=uv_missing; exit 82; }',
        '    LOCKED_RUFF_USED=0',
        *locked_ruff_bootstrap,
        '    if [ "$LOCKED_RUFF_USED" = "1" ]; then',
        '      git -C "$VERIFY_ROOT/repo" diff --quiet --no-ext-diff --no-textconv HEAD -- || { echo MCP_VERIFY_ENV_STAGE=locked_ruff; exit 82; }',
        f'      MCP_CHECK_PATH={_q(_LOCKED_RUFF_BIN_DIR)}:"$MCP_TRUSTED_PATH"',
        '      echo MCP_VERIFY_DEPENDENCY_BOOTSTRAP=locked_ruff',
        '    else',
        '    WHEELHOUSE_USED=0',
        '    WHEELHOUSE_MODE=wheelhouse',
        *wheelhouse_bootstrap,
        '    if [ "$WHEELHOUSE_USED" = "0" ]; then',
        '      (cd "$VERIFY_ROOT/repo" && env -u PYTHONPATH -u PYTHONHOME -u VIRTUAL_ENV uv sync --frozen --extra dev) >/dev/null 2>&1 || { echo MCP_VERIFY_ENV_STAGE=uv_sync; exit 82; }',
        '    else',
        '      git -C "$VERIFY_ROOT/repo" diff --quiet --no-ext-diff --no-textconv HEAD -- || { echo "MCP_VERIFY_ENV_STAGE=$WHEELHOUSE_MODE"; exit 82; }',
        '      echo "MCP_VERIFY_DEPENDENCY_BOOTSTRAP=$WHEELHOUSE_MODE"',
        '    fi',
        '    [ -d "$VERIFY_ROOT/repo/.venv/bin" ] && [ ! -L "$VERIFY_ROOT/repo/.venv" ] && [ ! -L "$VERIFY_ROOT/repo/.venv/bin" ] || { echo MCP_VERIFY_ENV_STAGE=venv_missing; exit 82; }',
        '    MCP_CHECK_PATH="$VERIFY_ROOT/repo/.venv/bin:$MCP_TRUSTED_PATH"',
        '    fi',
        "  fi",
        'elif [ "$CHECKS_PRESENT" = "1" ] && [ ! -e "$VERIFY_ROOT/repo/uv.lock" ] && [ ! -L "$VERIFY_ROOT/repo/uv.lock" ]; then',
        # Root requirements are supported by the specialized Python verifier too.
        # Keep a fresh environment outside the checked-out tree; never substitute
        # this unlocked path for a failed or unsupported locked bootstrap.
        '  HAS_REQUIREMENTS=0',
        '  for req in requirements.txt requirements-dev.txt requirements-test.txt; do',
        '    REQ="$VERIFY_ROOT/repo/$req"',
        '    if [ -L "$REQ" ] || { [ -e "$REQ" ] && [ ! -f "$REQ" ]; }; then echo MCP_VERIFY_ENV_STAGE=requirements_invalid; exit 82; fi',
        '    if [ -f "$REQ" ]; then HAS_REQUIREMENTS=1; fi',
        '  done',
        '  if [ "$HAS_REQUIREMENTS" = "1" ]; then',
        '    command -v uv >/dev/null 2>&1 || { echo MCP_VERIFY_ENV_STAGE=uv_missing; exit 82; }',
        '    REQ_ENV="$VERIFY_ROOT/requirements-venv"',
        '    (cd "$VERIFY_ROOT" && env -u PYTHONPATH -u PYTHONHOME -u VIRTUAL_ENV uv venv --python python3 "$REQ_ENV") >/dev/null 2>&1 || { echo MCP_VERIFY_ENV_STAGE=requirements_venv; exit 82; }',
        '    [ -d "$REQ_ENV/bin" ] && [ ! -L "$REQ_ENV" ] && [ ! -L "$REQ_ENV/bin" ] && [ -x "$REQ_ENV/bin/python3" ] || { echo MCP_VERIFY_ENV_STAGE=venv_missing; exit 82; }',
        "    cat >\"$VERIFY_ROOT/requirements_bootstrap.py\" <<'MCP_REQUIREMENTS_BOOTSTRAP_EOF'",
        *_REQUIREMENTS_BOOTSTRAP_SOURCE.splitlines(),
        "MCP_REQUIREMENTS_BOOTSTRAP_EOF",
        '    for req in requirements.txt requirements-dev.txt requirements-test.txt; do',
        '      REQ="$VERIFY_ROOT/repo/$req"',
        '      if [ -f "$REQ" ]; then',
        '        (cd "$VERIFY_ROOT/repo" && env -u PYTHONPATH -u PYTHONHOME -u VIRTUAL_ENV NO_COLOR=1 UV_NO_PROGRESS=1 '
        'python3 -I -S "$VERIFY_ROOT/requirements_bootstrap.py" "$req" "$REQ_ENV/bin/python3" "$REQ") '
        '2>/dev/null || { echo MCP_VERIFY_ENV_STAGE=requirements_sync; exit 82; }',
        '      fi',
        '    done',
        '    MCP_CHECK_PATH="$REQ_ENV/bin:$MCP_TRUSTED_PATH"',
        "  fi",
        "fi",
        'MCP_DEPENDENCY_CHECK_PATH=$MCP_CHECK_PATH',
    ]
    for index, check in enumerate(required_checks):
        lines.extend(
            [
                # Do not let a candidate's Python environment shadow an OS
                # tool whose availability was established on the image PATH.
                ('MCP_CHECK_PATH=$MCP_TRUSTED_PATH' if _is_static_systemd_check(check)
                 else 'MCP_CHECK_PATH=$MCP_DEPENDENCY_CHECK_PATH'),
                f"CHECK={_q(check)}",
                'git -C "$VERIFY_ROOT/repo" status --porcelain=v1 -z --untracked-files=all >"$VERIFY_ROOT/before.status" 2>/dev/null || exit 86',
                "python3 -c 'import time; print(time.monotonic_ns() // 1000000)' >\"$VERIFY_ROOT/t0\" || exit 86",
                '(cd "$VERIFY_ROOT/repo" && env -u PYTHONPATH -u PYTHONHOME -u VIRTUAL_ENV "PATH=$MCP_CHECK_PATH" /bin/sh -c "$CHECK") '
                '>"$VERIFY_ROOT/check.out" 2>"$VERIFY_ROOT/check.err"; rc=$?',
                "python3 -c 'import time; print(time.monotonic_ns() // 1000000)' >\"$VERIFY_ROOT/t1\" || exit 86",
                'git -C "$VERIFY_ROOT/repo" status --porcelain=v1 -z --untracked-files=all >"$VERIFY_ROOT/after.status" 2>/dev/null || exit 86',
                "python3 \"$VERIFY_ROOT/frame_builder.py\" \"$RUN_ID\" \"$IMAGE\" "
                f"{index} \"$CHECK\" \"$rc\" "
                '"$VERIFY_ROOT/before.status" "$VERIFY_ROOT/after.status" '
                '"$VERIFY_ROOT/t0" "$VERIFY_ROOT/t1" '
                '"$VERIFY_ROOT/check.out" "$VERIFY_ROOT/check.err" '
                '"$VERIFY_ROOT/repo" >"$VERIFY_ROOT/frame.out" 2>"$VERIFY_ROOT/frame.err" || exit 86',
                'cat "$VERIFY_ROOT/frame.out"',
                f'[ "$rc" -eq 0 ] || {{ printf "MCP_VERIFY_EXIT=%s\\nMCP_VERIFY_CHECK=%s\\n" "$rc" "{index}"; exit 83; }}',
            ]
        )
    lines.append("exit 0")
    return "\n".join(lines)


def _cfg_failure(
    message: str,
    *,
    code: str = "CANDIDATE_VERIFICATION_FAILED",
    phase: str = "push_preflight",
    retryable: bool = False,
) -> CandidateVerificationError:
    """A verifier preflight (config/boundary) denial, not retryable as-is."""
    return CandidateVerificationError(
        message,
        code=code,
        phase=phase,
        retryable=retryable,
        details={"phase": phase, "mutation_occurred": False},
    )


def _required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise _cfg_failure(
            f"{name} is required for isolated verification",
            code="VERIFIER_ENV_UNAVAILABLE",
            phase="verifier_env",
            retryable=False,
        )
    return value


def _verification_timeout() -> int:
    raw = os.environ.get("MCP_CANDIDATE_VERIFY_TIMEOUT_SECONDS", "1800").strip()
    try:
        value = int(raw)
    except ValueError as exc:
        raise _cfg_failure(
            "invalid candidate verifier timeout",
            code="VERIFIER_ENV_UNAVAILABLE",
            phase="verifier_env",
        ) from exc
    if value < 1 or value > 7200:
        raise _cfg_failure(
            "candidate verifier timeout is out of bounds",
            code="VERIFIER_ENV_UNAVAILABLE",
            phase="verifier_env",
        )
    return value


def _validated_volume_name() -> str:
    value = _required_env("MCP_TASK_CANDIDATE_VOLUME_NAME")
    if not _VOLUME_RE.fullmatch(value):
        raise _cfg_failure(
            "invalid candidate verifier volume name",
            code="VERIFIER_ENV_UNAVAILABLE",
            phase="verifier_env",
        )
    return value


def _validated_image() -> str:
    value = _required_env("MCP_VERIFIER_IMAGE")
    if (
        len(value) > 512
        or value.startswith("-")
        or any(ch.isspace() or ord(ch) < 32 for ch in value)
    ):
        raise _cfg_failure(
            "invalid candidate verifier image reference",
            code="VERIFIER_ENV_UNAVAILABLE",
            phase="verifier_env",
        )
    return value


def _pinned_image_reference(value: str) -> bool:
    return len(value) <= 512 and bool(
        re.fullmatch(r"(?:[a-zA-Z0-9][a-zA-Z0-9_./:-]*@)?sha256:[0-9a-f]{64}", value)
    )


def _selected_systemd_verifier_image(required_checks: list[str]) -> str | None:
    """Reuse the digest-pinned Debian MCP release for the *entire* check list.

    The deploy controller supplies this reference, never a project, check
    string or receipt. Ordinary contracts retain their existing executor or
    overlay. No cross-image receipt splicing or second candidate checkout.
    """
    if not any(_is_static_systemd_check(check) for check in required_checks):
        return None
    image = os.environ.get("MCP_SYSTEMD_VERIFIER_IMAGE", "")
    if not image:
        return None
    if (
        not _pinned_image_reference(image)
        or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_./:-]*/mcp-server@sha256:[0-9a-f]{64}", image)
        or image == _validated_image()
        or image != os.environ.get("MCP_COMPOSE_RUNNER_IMAGE", "")
    ):
        raise _cfg_failure(
            "invalid or non-current pinned systemd verifier release image",
            code="VERIFIER_ENV_UNAVAILABLE",
            phase="verifier_env",
        )
    return image


def _selected_verifier_image(required_checks: list[str]) -> tuple[str, str]:
    """Select an independently operator-pinned overlay for the qualified subset.

    Keep the ordinary SSHD image for all other checks. A later SSHD rollout
    automatically disables the old overlay pin; invalid opt-in fails closed.
    Neither a candidate nor an image-owned receipt may select the image.
    """
    base = _validated_image()
    overlay = os.environ.get("MCP_VERIFIER_OVERLAY_IMAGE", "")
    pinned_base = os.environ.get("MCP_VERIFIER_OVERLAY_BASE", "")
    if not overlay and not pinned_base:
        return base, ""
    if (not _pinned_image_reference(overlay) or not _pinned_image_reference(pinned_base)
            or overlay == pinned_base):
        raise _cfg_failure(
            "invalid private verifier overlay image/base pins",
            code="VERIFIER_ENV_UNAVAILABLE",
            phase="verifier_env",
        )
    if base != pinned_base or not _private_overlay_checks_compatible(overlay, required_checks):
        return base, ""
    return overlay, pinned_base


def _validated_android_sdk_host_path(value: str | None = None) -> str | None:
    """Validate the operator-configured host SDK path used by Docker bind mount.

    The path is interpreted by the Docker daemon on the host, not by this
    container. Validate its lexical shape here; Docker fails closed if the
    configured source is absent.
    """
    raw = os.environ.get("MCP_ANDROID_SDK_HOST_PATH", "") if value is None else value
    raw = raw.strip()
    if not raw:
        return None
    path = Path(raw)
    if (
        not path.is_absolute()
        or path == Path("/")
        or ".." in path.parts
        or "," in raw
        or any(ord(ch) < 32 for ch in raw)
    ):
        raise _cfg_failure(
            "invalid Android SDK host bind path",
            code="VERIFIER_ENV_UNAVAILABLE",
            phase="verifier_env",
        )
    return raw


def _candidate_store_root() -> Path:
    candidate_root_raw = _required_env("MCP_TASK_CANDIDATE_ROOT")
    candidate_root = Path(candidate_root_raw)
    if not candidate_root.is_absolute() or candidate_root == Path("/"):
        raise _cfg_failure(
            "invalid candidate verifier root",
            code="VERIFIER_ENV_UNAVAILABLE",
            phase="verifier_env",
        )
    return candidate_root.resolve()


def _validated_staging_root(staging_root: Path) -> Path:
    candidate_root = _candidate_store_root()
    staging = staging_root.resolve()
    try:
        staging.relative_to(candidate_root)
    except ValueError as exc:
        raise _cfg_failure(
            "candidate verifier source escapes candidate root",
            code="CANDIDATE_VOLUME_SUBPATH_INVALID",
            phase="source_resolution",
        ) from exc
    if not staging.is_dir():
        raise _cfg_failure(
            "candidate verifier source is unavailable",
            code="CANDIDATE_SOURCE_UNAVAILABLE",
            phase="source_resolution",
        )
    return staging


def _validated_volume_subpath(staging_root: Path) -> str:
    candidate_root = _candidate_store_root()
    staging = _validated_staging_root(staging_root)
    relative = staging.relative_to(candidate_root)
    if relative == Path(".") or not relative.parts:
        raise _cfg_failure(
            "candidate verifier must mount a task-scoped subpath",
            code="CANDIDATE_VOLUME_SUBPATH_INVALID",
            phase="source_resolution",
        )
    for part in relative.parts:
        if (
            part in {"", ".", ".."}
            or "," in part
            or any(ord(ch) < 32 for ch in part)
        ):
            raise _cfg_failure(
                "invalid candidate verifier volume subpath",
                code="CANDIDATE_VOLUME_SUBPATH_INVALID",
                phase="source_resolution",
            )
    return relative.as_posix()


def build_ephemeral_verifier_argv(
    *,
    staging_root: Path,
    volume_name: str,
    image: str,
    timeout_seconds: int,
    container_name: str | None = None,
    android_sdk_host_path: str | None = None,
    local_image_only: bool = False,
    systemd_release: bool = False,
) -> list[str]:
    """Build the fixed-security docker argv for one disposable verifier."""
    volume_subpath = _validated_volume_subpath(staging_root)
    execution_container_name = container_name or _new_verifier_container_name()
    validated_sdk_path = _validated_android_sdk_host_path(android_sdk_host_path)
    sdk_mount_args = (
        [
            "--mount",
            f"type=bind,src={validated_sdk_path},dst=/opt/android-sdk,readonly",
        ]
        if validated_sdk_path is not None
        else []
    )
    return [
        "docker",
        "run",
        *(["--pull", "never"] if local_image_only or systemd_release else []),
        "-i",
        "--rm",
        "--name",
        execution_container_name,
        "--init",
        "--network",
        "bridge",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges:true",
        "--pids-limit",
        "256",
        "--memory",
        "16g",
        "--cpus",
        "2.0",
        "--tmpfs",
        "/tmp:rw,nosuid,nodev,exec,size=8g",
        "--mount",
        f"type=volume,src={volume_name},dst={_CONTAINER_SOURCE},volume-subpath={volume_subpath},readonly",
        *sdk_mount_args,
        # The already-installed Debian release has its own user and declared
        # data volume. Override that volume with a bounded private tmpfs; no
        # application state, runtime env or Docker socket is inherited.
        *([
            "--workdir", "/tmp",
            "--no-healthcheck",
            "--env", "PATH=/usr/local/bin:/usr/bin:/bin",
            "--tmpfs", "/app/data:rw,nosuid,nodev,noexec,size=16m,mode=0700,uid=1000,gid=1000",
        ] if systemd_release else []),
        "--user",
        "1000:1000" if systemd_release else "mcpuser",
        "--entrypoint",
        "/usr/bin/timeout",
        image,
        "-s",
        "KILL",
        str(timeout_seconds),
        "/bin/sh",
        "-s",
    ]


def _run(
    runner: Callable[..., Any],
    argv: list[str],
    *,
    input_text: str | None = None,
    timeout: int,
) -> Any:
    return runner(
        argv,
        input=input_text,
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def _force_remove(runner: Callable[..., Any], container_name: str) -> Literal["removed", "absent", "unproven"]:
    """Observe removal or exact-name absence, not historical lifetime proof.

    Normal --rm may have already removed the container. A failed rm is not
    evidence of absence; require a successful, empty daemon inventory instead.
    The name is generated here, not supplied by candidate code.
    """
    if not re.fullmatch(r"mcp-candidate-verifier-[0-9a-f]{24}", container_name):
        return "unproven"
    try:
        removed = _run(runner, ["docker", "rm", "-f", container_name], timeout=30)
        rc = getattr(removed, "returncode", None)
        if type(rc) is int and rc == 0:
            return "removed"
    except (OSError, subprocess.TimeoutExpired):
        pass
    try:
        inventory = _run(
            runner,
            ["docker", "ps", "-a", "--no-trunc", "--filter",
             f"name=^/{container_name}$", "--format", "{{.Names}}"],
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unproven"
    rc = getattr(inventory, "returncode", None)
    absent = (
        type(rc) is int and rc == 0
        and getattr(inventory, "stdout", None) == ""
        and getattr(inventory, "stderr", None) == ""
    )
    return "absent" if absent else "unproven"


def _mark_cleanup_unproven(error: CandidateVerificationError) -> None:
    # Preserve the primary failure, but never recommend another attempt
    # while the execution-scoped cleanup observation is unavailable.
    error.retryable = False
    error.details["cleanup_observation"] = "unproven"


def verify_candidate_via_docker(
    *,
    staging_root: Path,
    expected_sha: str,
    required_checks: list[str],
    runner: Callable[..., Any] = subprocess.run,
    source_bundle: bool = False,
) -> dict[str, Any]:
    """Verify one candidate in a fresh container; return the check receipt.

    Returns a structured, validated receipt:
    ``{"expected_sha", "verifier_image", "check_count", "checks"}`` where each
    ``checks`` entry is a redacted, bounded per-check receipt (command identity,
    duration, exit code, primary-tool provenance, and before/after git status
    digests).  Any untrustworthy or malformed frame fails closed.  Existing
    callers that ignore the return value remain compatible.
    """
    staging = _validated_staging_root(staging_root)
    volume_name = _validated_volume_name()
    systemd_image = _selected_systemd_verifier_image(required_checks)
    image, overlay_base = (systemd_image, "") if systemd_image else _selected_verifier_image(required_checks)
    timeout = _verification_timeout()
    container_name = _new_verifier_container_name()
    run_id = secrets.token_hex(16)
    script = build_candidate_verifier_script(
        staging_root=staging,
        expected_sha=expected_sha,
        required_checks=required_checks,
        run_id=run_id,
        verifier_image=image,
        source_bundle=source_bundle,
        overlay_base_image=overlay_base,
    )
    argv = build_ephemeral_verifier_argv(
        staging_root=staging,
        volume_name=volume_name,
        image=image,
        timeout_seconds=timeout,
        container_name=container_name,
        android_sdk_host_path=_validated_android_sdk_host_path(),
        local_image_only=bool(overlay_base),
        systemd_release=systemd_image is not None,
    )

    cleanup: Literal["removed", "absent", "unproven"] = "unproven"
    dispatch_uncertain = False
    try:
        try:
            result = _run(runner, argv, input_text=script, timeout=timeout + 60)
        except subprocess.TimeoutExpired as exc:
            dispatch_uncertain = True
            raise CandidateVerificationError(
                "isolated candidate verification timed out",
                code="VERIFIER_BOOTSTRAP_FAILED",
                phase="verifier_bootstrap",
                retryable=True,
                details={
                    "phase": "verifier_bootstrap",
                    "mutation_occurred": False,
                    "exit_code": 124,
                },
            ) from exc
        except OSError as exc:
            dispatch_uncertain = True
            raise CandidateVerificationError(
                "isolated candidate verifier is unavailable",
                code="VERIFIER_ENV_UNAVAILABLE",
                phase="verifier_env",
                retryable=True,
                details={
                    "phase": "verifier_env",
                    "mutation_occurred": False,
                },
            ) from exc
        finally:
            # --rm handles normal completion. An unsuccessful forced removal
            # requires a fresh exact-name inventory; never infer absence from
            # daemon error text. This is not a durable create/exit fence.
            cleanup = _force_remove(runner, container_name)
    except BaseException as exc:
        # An empty inventory after loss of the Docker client is not a
        # create/exit fence: the daemon could still be processing creation.
        if cleanup == "unproven" or (dispatch_uncertain and cleanup == "absent"):
            if isinstance(exc, CandidateVerificationError):
                _mark_cleanup_unproven(exc)
                exc.details["cleanup_inventory"] = cleanup
            else:
                logger.warning("verifier container cleanup observation unproven")
        raise

    returncode = getattr(result, "returncode", None)
    exit_code = int(returncode) if returncode is not None else 1
    if exit_code != 0:
        error = _structured_verifier_failure(
            exit_code,
            checks=required_checks,
            stdout=getattr(result, "stdout", "") or "",
            stderr=getattr(result, "stderr", "") or "",
            run_id=run_id,
            verifier_image=image,
        )
        if cleanup == "unproven":
            _mark_cleanup_unproven(error)
        raise error
    if cleanup == "unproven":
        raise CandidateVerificationError(
            "isolated verifier cleanup could not be confirmed",
            code="VERIFIER_ENV_UNAVAILABLE",
            phase="verifier_env",
            retryable=False,
            details={
                "phase": "verifier_env",
                "mutation_occurred": False,
                "cleanup_observation": "unproven",
            },
        )

    checks = _parse_check_receipts(
        getattr(result, "stdout", "") or "",
        run_id=run_id,
        verifier_image=image,
        required_checks=required_checks,
    )
    return {
        "expected_sha": expected_sha,
        "verifier_image": image,
        "check_count": len(checks),
        "checks": checks,
    }


def _is_under_candidate_store(path: Path) -> bool:
    candidate_root = _candidate_store_root()
    try:
        path.resolve().relative_to(candidate_root)
    except ValueError:
        return False
    return True


def _git_env(home: Path) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
    }


def _staging_identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def _bundle_identity(info: os.stat_result) -> tuple[int, ...]:
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("unsafe verifier bundle")
    return (
        info.st_dev, info.st_ino, info.st_mode, info.st_size,
        info.st_mtime_ns, info.st_ctime_ns,
    )


def _cleanup_workspace_bundle(
    staging: Path, fd: int, bundle_identity: tuple[int, ...] | None,
) -> None:
    """Remove only our unchanged transport file and empty staging directory."""
    try:
        if _staging_identity(staging.lstat()) != _staging_identity(os.fstat(fd)):
            raise ValueError("staging directory changed")
        entries = os.listdir(fd)
        if bundle_identity is not None:
            if entries != ["source.bundle"] or _bundle_identity(
                os.stat("source.bundle", dir_fd=fd, follow_symlinks=False)
            ) != bundle_identity:
                raise ValueError("staging bundle changed")
            os.unlink("source.bundle", dir_fd=fd)
        elif entries:
            raise ValueError("unverified staging contents")
        if _staging_identity(staging.lstat()) != _staging_identity(os.fstat(fd)):
            raise ValueError("staging directory changed")
        staging.rmdir()
    except (OSError, ValueError):
        # Never recursively remove unknown work or replace a verification
        # result with a cleanup error. Historical recovery is separate.
        logger.warning("verifier workspace bundle cleanup deferred")


@contextmanager
def _materialize_workspace_source(workspace_root: Path, expected_sha: str) -> Iterator[Path]:
    """Lease one exact self-contained bundle in the candidate volume.

    The verifier clones this read-only bundle inside its isolated container.
    Keep the original staging identity for nonrecursive cleanup.
    """
    workspace = workspace_root.resolve()
    if not re.fullmatch(r"[0-9a-f]{40}", expected_sha):
        raise _cfg_failure(
            "registered delivery workspace commit is invalid",
            code="CANDIDATE_SOURCE_UNAVAILABLE",
            phase="source_resolution",
        )
    if not workspace.is_dir() or not (workspace / ".git").exists():
        raise _cfg_failure(
            "registered delivery workspace must be a Git worktree",
            code="CANDIDATE_SOURCE_UNAVAILABLE",
            phase="source_resolution",
        )
    candidate_root = _candidate_store_root()
    materialized_root = candidate_root / "verified-workspaces"
    try:
        materialized_root.mkdir(parents=True, exist_ok=True)
        staging = Path(
            tempfile.mkdtemp(
                prefix=f"verified-workspace-{expected_sha[:12]}-",
                dir=str(materialized_root),
            )
        )
        fd = os.open(staging, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        raise _cfg_failure(
            "candidate verifier staging root is unavailable",
            code="VERIFIER_ENV_UNAVAILABLE",
            phase="verifier_env",
            retryable=True,
        ) from exc

    bundle_identity = None
    retain_bundle = False
    try:
        try:
            materialize_registered_commit_bundle(
                source_root=workspace,
                expected_sha=expected_sha,
                destination=staging,
                base_env=_git_env(staging),
                timeout=120,
            )
        except RegisteredSourceCloneError as exc:
            raise CandidateVerificationError(
                "candidate verifier could not materialize registered workspace source",
                code="CANDIDATE_SOURCE_UNAVAILABLE",
                phase="source_resolution",
                retryable=exc.retryable,
                details={
                    "phase": "source_resolution",
                    "materialization_phase": exc.phase,
                    "exit_code": exc.exit_code,
                    "mutation_occurred": False,
                },
            ) from exc
        try:
            if (
                _staging_identity(staging.lstat()) != _staging_identity(os.fstat(fd))
                or os.listdir(fd) != ["source.bundle"]
            ):
                raise ValueError("staging directory changed")
            bundle_identity = _bundle_identity(
                os.stat("source.bundle", dir_fd=fd, follow_symlinks=False)
            )
        except (OSError, ValueError) as exc:
            raise _cfg_failure(
                "candidate verifier bundle identity is unavailable",
                code="CANDIDATE_SOURCE_UNAVAILABLE",
                phase="source_resolution",
            ) from exc
        try:
            yield staging
        except CandidateVerificationError as exc:
            retain_bundle = exc.details.get("cleanup_observation") == "unproven"
            raise
        except BaseException:
            # An interruption may have lost the Docker create/exit evidence.
            # Do not destroy a transport file potentially still in use.
            retain_bundle = True
            raise
    finally:
        try:
            if retain_bundle:
                logger.warning("verifier workspace bundle retained pending cleanup reconciliation")
            else:
                _cleanup_workspace_bundle(staging, fd, bundle_identity)
        finally:
            os.close(fd)


def verify_workspace_via_docker(
    *,
    workspace_root: Path,
    expected_sha: str,
    required_checks: list[str],
    runner: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    """Verify a registered delivery workspace in the isolated Docker verifier.

    Forwards the structured candidate receipt unchanged.
    """
    workspace = workspace_root.resolve()
    if _is_under_candidate_store(workspace):
        return verify_candidate_via_docker(
            staging_root=workspace,
            expected_sha=expected_sha,
            required_checks=required_checks,
            runner=runner,
        )

    with _materialize_workspace_source(workspace, expected_sha) as staging:
        return verify_candidate_via_docker(
            staging_root=staging,
            expected_sha=expected_sha,
            required_checks=required_checks,
            runner=runner,
            source_bundle=True,
        )
