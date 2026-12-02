"""Bounded observations of the managed Git subprocess, never retry authority."""

from __future__ import annotations


def safe_transport_failure(value: object) -> dict[str, str | int] | None:
    """Return only the fixed diagnostic vocabulary, never raw subprocess output."""
    if not isinstance(value, dict):
        return None
    kind = value.get("kind")
    if not isinstance(kind, str):
        return None
    if kind in ("timeout", "os_error") and set(value) == {"kind"}:
        return {"kind": kind}
    if kind == "nonzero_exit" and set(value) == {"kind", "exit_code"}:
        code = value["exit_code"]
        if type(code) is int and -255 <= code <= 255 and code != 0:
            return {"kind": "nonzero_exit", "exit_code": code}
    return None
