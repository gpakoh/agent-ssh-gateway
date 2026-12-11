#!/usr/bin/env python3
"""Host-operator deployment contract admission, execution and durable receipt.

No MCP caller may supply an executable, pathname, environment, or command
arguments. The host operator installs versioned phase executables and their
manifest in a fixed root-owned registry. Application semantics (including the
actual storage fence, pending-deploy check, protected resources and rollback)
remain the responsibility of those reviewed phase executables.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import secrets
import selectors
import signal
import stat
import subprocess
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

REGISTRY_ROOT = Path("/etc/ssh-gateway/deployment-contracts")
STATE_ROOT = Path("/var/lib/ssh-gateway/deployment-contracts")
PHASE_STATUS = {
    "prepare": "ready", "apply": "applied", "verify": "verified",
    "rollback": "rolled_back", "verify_rollback": "rollback_verified",
}
PHASES = tuple(PHASE_STATUS)
NAME = re.compile(r"[a-z][a-z0-9_-]{0,63}\Z")
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
SHA1 = re.compile(r"[0-9a-f]{40}\Z")
MAX_MANIFEST = 16384
MAX_PROGRAM = 8 * 1024 * 1024
MAX_RECEIPT = 4096
MAX_PREDECESSORS = 32
JOURNAL_STATES = {
    "started", "uncertain", "verified", "rollback_started",
    "rollback_uncertain", "rolled_back",
}


class ContractError(RuntimeError):
    """Fixed, non-secret failure classification."""


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _object(raw: bytes, error: str) -> dict[str, Any]:
    try:
        value = json.loads(raw, object_pairs_hook=_unique_pairs)
        if not isinstance(value, dict):
            raise ValueError("not object")
        return value
    except (ValueError, UnicodeError, RecursionError):
        raise ContractError(error) from None


def _matches(pattern: re.Pattern[str], value: Any) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _valid_predecessor(value: Any, name: str, version: int) -> bool:
    fields = {"contract", "registration_sha256", "plan_token", "journal_sha256"}
    if version == 3:
        fields.add("status")
    return (
        isinstance(value, dict)
        and set(value) == fields
        and (version == 2 or (version == 3 and value["status"] == "verified"))
        and _matches(NAME, value["contract"])
        and value["contract"] != name
        and all(_matches(SHA256, value[key]) for key in
                ("registration_sha256", "plan_token", "journal_sha256"))
    )


def _check_name(name: str) -> None:
    if not _matches(NAME, name):
        raise ContractError("invalid_contract_id")


def _safe_info(info: os.stat_result, owner: int, *, directory: bool, private: bool = False) -> None:
    expected_type = stat.S_ISDIR if directory else stat.S_ISREG
    if (
        not expected_type(info.st_mode) or info.st_uid != owner
        or info.st_mode & 0o022 or (private and info.st_mode & 0o077)
        or (not directory and (info.st_nlink != 1 or info.st_mode & 0o7000))
    ):
        raise ContractError("unsafe_operator_file")


@contextlib.contextmanager
def _directory(path: Path | str, owner: int, *, parent_fd: int | None = None,
               private: bool = False) -> Iterator[int]:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                 dir_fd=parent_fd)
    try:
        _safe_info(os.fstat(fd), owner, directory=True, private=private)
        yield fd
    finally:
        os.close(fd)


@contextlib.contextmanager
def _regular(name: str, parent_fd: int, owner: int, *, private: bool = False,
             executable: bool = False) -> Iterator[int]:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                 dir_fd=parent_fd)
    try:
        info = os.fstat(fd)
        _safe_info(info, owner, directory=False, private=private)
        if executable and not info.st_mode & stat.S_IXUSR:
            raise ContractError("phase_not_executable")
        yield fd
    finally:
        os.close(fd)


def _read(fd: int, maximum: int) -> bytes:
    if os.fstat(fd).st_size > maximum:
        raise ContractError("operator_file_oversized")
    os.lseek(fd, 0, os.SEEK_SET)
    chunks = bytearray()
    while len(chunks) <= maximum:
        block = os.read(fd, min(65536, maximum + 1 - len(chunks)))
        if not block:
            break
        chunks.extend(block)
    if len(chunks) > maximum:
        raise ContractError("operator_file_oversized")
    os.lseek(fd, 0, os.SEEK_SET)
    return bytes(chunks)


def _run_phase(fd: int, phase: str, request: dict[str, Any], timeout: int) -> dict[str, Any]:
    """Execute the already-open, hash-checked operator program, not caller argv.

    A bounded output reader and process-group termination limit local resource
    use. Neither process exit nor termination proves absence of side effects.
    """
    deadline = time.monotonic() + timeout
    proc = subprocess.Popen(
        [f"/proc/self/fd/{fd}"],
        pass_fds=(fd,), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, start_new_session=True, cwd="/",
        env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8"},
    )
    finished = False
    try:
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(_canonical(request))
        proc.stdin.close()
        output = bytearray()
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)
            while True:
                left = deadline - time.monotonic()
                if left <= 0 or not selector.select(left):
                    raise ContractError("phase_outcome_unknown")
                block = os.read(proc.stdout.fileno(), min(4096, MAX_RECEIPT + 1 - len(output)))
                if not block:
                    break
                output.extend(block)
                if len(output) > MAX_RECEIPT:
                    raise ContractError("invalid_phase_receipt")
        if proc.wait(timeout=max(0.01, deadline - time.monotonic())) != 0:
            raise ContractError("phase_outcome_unknown")
        receipt = _object(bytes(output), "invalid_phase_receipt")
        finished = True
        return receipt
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ContractError("phase_outcome_unknown") from exc
    finally:
        if not finished:
            # Even an exited leader can leave a child holding stdout open.
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=2)
        if proc.stdin is not None:
            proc.stdin.close()
        if proc.stdout is not None:
            proc.stdout.close()


class OperatorContracts:
    """One-shot, versioned operator contracts; no runtime registration API."""

    def __init__(
        self, registry: Path, state: Path, *, owner_uid: int = 0,
        run_phase: Callable[[int, str, dict[str, Any], int], dict[str, Any]] = _run_phase,
        expected_registration: str | None = None,
    ):
        self.registry = registry
        self.state = state
        self.owner = owner_uid
        self.run_phase = run_phase
        self.expected_registration = expected_registration

    @contextlib.contextmanager
    def _registration(self, name: str) -> Iterator[tuple[dict[str, Any], str, dict[str, int]]]:
        _check_name(name)
        try:
            with contextlib.ExitStack() as stack:
                root_fd = stack.enter_context(_directory(self.registry, self.owner))
                dir_fd = stack.enter_context(_directory(name, self.owner, parent_fd=root_fd))
                manifest_fd = stack.enter_context(_regular("contract.json", dir_fd, self.owner))
                raw = _read(manifest_fd, MAX_MANIFEST)
                registration = _digest(raw)
                if self.expected_registration is not None and registration != self.expected_registration:
                    raise ContractError("registration_changed")
                spec = _object(raw, "invalid_registration")
                if (
                    type(spec.get("version")) is not int or spec["version"] not in (1, 2, 3)
                    or set(spec) != ({"version", "project", "revision", "phases", "timeout_seconds"}
                                     | ({"predecessor"} if spec["version"] >= 2 else set()))
                    or (spec["version"] >= 2 and not _valid_predecessor(
                        spec["predecessor"], name, spec["version"]))
                    or not _matches(NAME, spec["project"])
                    or not _matches(SHA1, spec["revision"])
                    or type(spec["timeout_seconds"]) is not int
                    or not 1 <= spec["timeout_seconds"] <= 900
                    or not isinstance(spec["phases"], dict) or set(spec["phases"]) != set(PHASES)
                ):
                    raise ContractError("invalid_registration")
                programs: dict[str, int] = {}
                for phase in PHASES:
                    fd = stack.enter_context(_regular(phase, dir_fd, self.owner, executable=True))
                    expected = spec["phases"][phase]
                    if not _matches(SHA256, expected) or _digest(_read(fd, MAX_PROGRAM)) != expected:
                        raise ContractError("phase_digest_mismatch")
                    programs[phase] = fd
                yield spec, registration, programs
        except OSError:
            raise ContractError("operator_registration_unavailable") from None

    @contextlib.contextmanager
    def _locked(self, name: str) -> Iterator[int]:
        _check_name(name)
        try:
            with _directory(self.state, self.owner, private=True) as state_fd:
                lock = os.open(
                    name + ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
                    0o600, dir_fd=state_fd,
                )
                try:
                    _safe_info(os.fstat(lock), self.owner, directory=False, private=True)
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        raise ContractError("contract_contended") from None
                    yield state_fd
                finally:
                    os.close(lock)
        except OSError:
            raise ContractError("operator_state_unavailable") from None

    @contextlib.contextmanager
    def _project_guard(self, state_fd: int, name: str, project: str,
                       predecessor: dict[str, Any] | None = None) -> Iterator[None]:
        # A successor is not a replay or a journal reset. Under the same
        # project lock, admit only a complete exact chain of immutable
        # predecessors pinned by the operator's registration. Legacy v2
        # links require uncertain; explicit v3 links require verified.
        # Old contracts and sibling successors cannot cross the new journal.
        lock = os.open(
            ".project-" + project + ".lock",
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600, dir_fd=state_fd,
        )
        try:
            _safe_info(os.fstat(lock), self.owner, directory=False, private=True)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ContractError("project_contended") from None
            entries = os.listdir(state_fd)
            if len(entries) > 1024:
                raise ContractError("operator_journal_inventory_oversized")
            ancestors: set[str] = set()
            link = predecessor
            while link is not None:
                other = link["contract"]
                if other == name or other in ancestors or len(ancestors) >= MAX_PREDECESSORS:
                    raise ContractError("invalid_predecessor_chain")
                record = self._journal_record(state_fd, other)
                if record is None:
                    raise ContractError("predecessor_journal_missing")
                journal, digest = record
                if (
                    journal["project"] != project
                    or journal["status"] != link.get("status", "uncertain")
                    or journal["registration_sha256"] != link["registration_sha256"]
                    or journal["plan_token"] != link["plan_token"]
                    or digest != link["journal_sha256"]
                ):
                    raise ContractError("predecessor_journal_mismatch")
                ancestors.add(other)
                link = journal.get("predecessor")
            for entry in entries:
                if not entry.endswith(".json") or entry == name + ".json":
                    continue
                other = entry[:-5]
                _check_name(other)
                journal = self._journal(state_fd, other)
                if journal is None or (journal["project"] == project and other not in ancestors):
                    raise ContractError("project_operation_already_recorded")
            yield
        finally:
            os.close(lock)

    def _journal_record(self, state_fd: int, name: str) -> tuple[dict[str, Any], str] | None:
        _check_name(name)
        try:
            with _regular(name + ".json", state_fd, self.owner, private=True) as fd:
                raw = _read(fd, MAX_RECEIPT)
                value = _object(raw, "invalid_journal")
        except FileNotFoundError:
            return None
        if (
            type(value.get("version")) is not int or value["version"] not in (1, 2, 3)
            or set(value) != ({"version", "contract", "project", "registration_sha256", "plan_sha256",
                              "plan_token", "status"}
                             | ({"predecessor"} if value["version"] >= 2 else set()))
            or (value["version"] >= 2 and not _valid_predecessor(
                value["predecessor"], name, value["version"]))
            or value["contract"] != name or not _matches(NAME, value["project"])
            or not isinstance(value["status"], str) or value["status"] not in JOURNAL_STATES
            or any(not _matches(SHA256, value[key]) for key in
                   ("registration_sha256", "plan_sha256", "plan_token"))
            or value["plan_token"] != self._token(name, value["registration_sha256"], value["plan_sha256"])
        ):
            raise ContractError("invalid_journal")
        return value, _digest(raw)

    def _journal(self, state_fd: int, name: str) -> dict[str, Any] | None:
        record = self._journal_record(state_fd, name)
        return record[0] if record is not None else None

    @staticmethod
    def _same_registration(journal: dict[str, Any], spec: dict[str, Any], registration: str) -> bool:
        return (
            journal["registration_sha256"] == registration
            and journal["project"] == spec["project"]
            and journal["version"] == spec["version"]
            and journal.get("predecessor") == spec.get("predecessor")
        )

    def _persist(self, state_fd: int, name: str, value: dict[str, Any]) -> None:
        temporary = "." + name + "." + secrets.token_hex(16)
        fd = os.open(
            temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600, dir_fd=state_fd,
        )
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(_canonical(value) + b"\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, name + ".json", src_dir_fd=state_fd, dst_dir_fd=state_fd)
            os.fsync(state_fd)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=state_fd)

    @staticmethod
    def _token(name: str, registration: str, plan: str) -> str:
        return _digest(_canonical({"version": 1, "contract": name,
                                   "registration_sha256": registration, "plan_sha256": plan}))

    def _phase(self, name: str, spec: dict[str, Any], programs: dict[str, int],
               phase: str, plan: str | None) -> str:
        request = {"version": 1, "contract": name, "project": spec["project"],
                   "revision": spec["revision"], "phase": phase, "plan_sha256": plan}
        try:
            receipt = self.run_phase(programs[phase], phase, request, spec["timeout_seconds"])
        except (OSError, subprocess.SubprocessError):
            raise ContractError("phase_outcome_unknown") from None
        if (
            not isinstance(receipt, dict) or set(receipt) != {"version", "status", "plan_sha256"}
            or type(receipt["version"]) is not int or receipt["version"] != 1
            or receipt["status"] != PHASE_STATUS[phase]
            or not _matches(SHA256, receipt["plan_sha256"])
            or (plan is not None and receipt["plan_sha256"] != plan)
        ):
            raise ContractError("invalid_phase_receipt")
        return receipt["plan_sha256"]

    @staticmethod
    def _public(value: dict[str, Any]) -> dict[str, Any]:
        # The existing MCP wire receipt remains v1. The manifest digest
        # binds the full successor spec; lineage stays in the private journal.
        return {**{k: v for k, v in value.items() if k != "predecessor"},
                "version": 1, "authorizes_mutation": False, "accepted_lkg": False}

    def prepare(self, name: str) -> dict[str, Any]:
        with (
            self._locked(name) as state_fd,
            self._registration(name) as (spec, reg, programs),
            self._project_guard(state_fd, name, spec["project"], spec.get("predecessor")),
        ):
            if self._journal(state_fd, name) is not None:
                raise ContractError("operation_already_recorded")
            plan = self._phase(name, spec, programs, "prepare", None)
            return self._public({"version": 1, "contract": name, "project": spec["project"],
                                 "status": "ready",
                                 "registration_sha256": reg, "plan_sha256": plan,
                                 "plan_token": self._token(name, reg, plan)})

    def status(self, name: str) -> dict[str, Any]:
        with self._locked(name) as state_fd, self._registration(name) as (spec, reg, _):
            value = self._journal(state_fd, name)
            if value is not None and not self._same_registration(value, spec, reg):
                raise ContractError("registration_changed")
            return self._public(value or {"version": 1, "contract": name, "project": spec["project"],
                                          "registration_sha256": reg, "status": "absent"})

    def apply(self, name: str, token: str) -> dict[str, Any]:
        if not _matches(SHA256, token):
            raise ContractError("invalid_plan_token")
        with (
            self._locked(name) as state_fd,
            self._registration(name) as (spec, reg, programs),
            self._project_guard(state_fd, name, spec["project"], spec.get("predecessor")),
        ):
            previous = self._journal(state_fd, name)
            if previous is not None:
                if (previous["status"] == "verified" and previous["plan_token"] == token
                        and self._same_registration(previous, spec, reg)):
                    return self._public(previous)
                raise ContractError("unresolved_operation")
            plan = self._phase(name, spec, programs, "prepare", None)
            if self._token(name, reg, plan) != token:
                raise ContractError("plan_changed")
            journal = {"version": spec["version"], "contract": name, "project": spec["project"],
                       "registration_sha256": reg,
                       "plan_sha256": plan, "plan_token": token, "status": "started"}
            if spec["version"] >= 2:
                journal["predecessor"] = spec["predecessor"]
            self._persist(state_fd, name, journal)
            try:
                self._phase(name, spec, programs, "apply", plan)
                self._phase(name, spec, programs, "verify", plan)
            except ContractError:
                journal["status"] = "uncertain"
                self._persist(state_fd, name, journal)
                raise ContractError("phase_outcome_unknown") from None
            journal["status"] = "verified"
            self._persist(state_fd, name, journal)
            return self._public(journal)

    def rollback(self, name: str, token: str) -> dict[str, Any]:
        if not _matches(SHA256, token):
            raise ContractError("invalid_plan_token")
        with (
            self._locked(name) as state_fd,
            self._registration(name) as (spec, reg, programs),
            self._project_guard(state_fd, name, spec["project"], spec.get("predecessor")),
        ):
            journal = self._journal(state_fd, name)
            if (journal is None or journal["plan_token"] != token
                    or not self._same_registration(journal, spec, reg)):
                raise ContractError("rollback_identity_mismatch")
            if journal["status"] == "rolled_back":
                return self._public(journal)
            if journal["status"] not in {"started", "uncertain", "verified"}:
                raise ContractError("unresolved_rollback")
            journal["status"] = "rollback_started"
            self._persist(state_fd, name, journal)
            try:
                self._phase(name, spec, programs, "rollback", journal["plan_sha256"])
                self._phase(name, spec, programs, "verify_rollback", journal["plan_sha256"])
            except ContractError:
                journal["status"] = "rollback_uncertain"
                self._persist(state_fd, name, journal)
                raise ContractError("phase_outcome_unknown") from None
            journal["status"] = "rolled_back"
            self._persist(state_fd, name, journal)
            return self._public(journal)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("prepare", "apply", "status", "rollback"))
    parser.add_argument("contract")
    parser.add_argument("--plan-token")
    parser.add_argument("--registration-sha256", required=True)
    args = parser.parse_args()
    try:
        if os.geteuid() != 0:
            raise ContractError("host_operator_required")
        # Fixed trusted roots only, with no symlink/writable ancestry.
        for root in (REGISTRY_ROOT, STATE_ROOT):
            for ancestor in reversed(root.parents):
                with _directory(ancestor, 0):
                    pass
        if not _matches(SHA256, args.registration_sha256):
            raise ContractError("invalid_registration_digest")
        runner = OperatorContracts(REGISTRY_ROOT, STATE_ROOT,
                                   expected_registration=args.registration_sha256)
        if args.phase in {"apply", "rollback"}:
            result = getattr(runner, args.phase)(args.contract, args.plan_token)
        elif args.plan_token is None:
            result = getattr(runner, args.phase)(args.contract)
        else:
            raise ContractError("unexpected_plan_token")
        print(_canonical(result).decode())
        return 0
    except ContractError as exc:
        print(_canonical({"version": 1, "status": "refused", "reason": str(exc),
                          "authorizes_mutation": False, "accepted_lkg": False}).decode())
        return 1
    except (OSError, ValueError, TypeError):
        print('{"version":1,"status":"refused","reason":"operator_state_unavailable",'
              '"authorizes_mutation":false,"accepted_lkg":false}')
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
