"""Session-scoped diagnostics for external MCP tool-surface parity.

The server-local MCP tool manager remains authoritative for registration.  Any
external tool list supplied by a client is an unverified attestation used only
for diagnostics; it must never become process-global truth or an implicit
mutation precondition.
"""

from __future__ import annotations

import copy
import re
import threading
from dataclasses import dataclass
from typing import Any

MAX_CLIENT_VISIBLE_TOOL_NAMES = 256
MAX_CLIENT_VISIBLE_TOOL_NAME_BYTES = 128
MAX_CLIENT_VISIBLE_TOOL_NAMES_BYTES = 16 * 1024
MAX_REQUIRED_GUARD_TOOL_NAMES = 32
MAX_CLIENT_TOOLSET_HASH_BYTES = 128
MAX_CLIENT_VISIBLE_SCHEMAS = 256
MAX_CLIENT_VISIBLE_SCHEMA_BYTES = 64 * 1024
# Per-call chunks stay capped at MAX_CLIENT_VISIBLE_SCHEMA_BYTES (the full
# 208-tool client repr is ~82 KiB, so one call can never attest it), but the
# session-bound accumulated set may exceed one chunk's cap so chunked
# attestation can still reach "ok".  The accumulated total is still bounded
# (count + bytes) so a client cannot grow server memory without limit.
MAX_ACCUMULATED_CLIENT_VISIBLE_SCHEMA_BYTES = 1024 * 1024

_TOOL_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_TOOLSET_HASH_RE = re.compile(r"sha256:[0-9a-f]{64}")
_NON_CANONICAL_KEYS = {"description", "title", "examples"}


@dataclass(frozen=True)
class ClientSurfaceAttestation:
    """One client-reported tool catalog bound to one server lifecycle."""

    auth_identity: str
    toolset_hash: str
    names: tuple[str, ...]
    complete: bool


_SESSION_ATTESTATIONS: dict[object, ClientSurfaceAttestation] = {}
_SESSION_TOOL_LIST_REFRESH_HASHES: dict[object, str] = {}
# Session-bound accumulation of chunked client schema attestations.
# Keyed by the server-created lifecycle owner; each entry records the
# auth identity and server toolset hash the accumulated set was bound to.
# A chunk arriving under a different identity or toolset hash invalidates
# the previous set (the server surface it was compared against changed).
_SESSION_SCHEMA_ATTESTATIONS: dict[object, tuple[str, str, dict[str, dict[str, Any]]]] = {}
# Serializes read-modify-write on the schema-attestation stores above.
# gateway_tools_manifest handlers run synchronously inside _run_gateway, but
# distinct sessions (lifecycle owners) may be served on different threads;
# the lock keeps chunk merges and stale-entry eviction atomic.
_SESSION_SCHEMA_ATTESTATIONS_LOCK = threading.Lock()


def _normalize_tool_names(names: list[str], *, max_names: int) -> tuple[str, ...]:
    if not isinstance(names, list):
        raise ValueError("tool names must be a list")
    if len(names) > max_names:
        raise ValueError(f"tool names exceed maximum count {max_names}")

    total_bytes = 0
    normalized: list[str] = []
    for name in names:
        if not isinstance(name, str):
            raise ValueError("tool name must be a string")
        encoded = name.encode("utf-8")
        if not encoded:
            raise ValueError("tool name must not be empty")
        if len(encoded) > MAX_CLIENT_VISIBLE_TOOL_NAME_BYTES:
            raise ValueError(f"tool name exceeds {MAX_CLIENT_VISIBLE_TOOL_NAME_BYTES} UTF-8 bytes")
        total_bytes += len(encoded)
        if total_bytes > MAX_CLIENT_VISIBLE_TOOL_NAMES_BYTES:
            raise ValueError(
                f"tool names exceed {MAX_CLIENT_VISIBLE_TOOL_NAMES_BYTES} aggregate UTF-8 bytes"
            )
        if _TOOL_NAME_RE.fullmatch(name) is None:
            raise ValueError(f"invalid tool name: {name!r}")
        normalized.append(name)

    return tuple(sorted(set(normalized)))


def normalize_client_visible_tool_names(names: list[str]) -> tuple[str, ...]:
    """Validate, deduplicate, and sort one client-visible tool report."""

    return _normalize_tool_names(names, max_names=MAX_CLIENT_VISIBLE_TOOL_NAMES)


def normalize_required_guard_tool_names(names: list[str]) -> tuple[str, ...]:
    """Validate bounded call-context guard requirements."""

    return _normalize_tool_names(names, max_names=MAX_REQUIRED_GUARD_TOOL_NAMES)


def normalize_client_visible_schemas(
    schemas: dict[str, Any] | None,
    *,
    max_bytes: int = MAX_CLIENT_VISIBLE_SCHEMA_BYTES,
) -> dict[str, dict[str, Any]] | None:
    """Validate bounded client-reported callable schemas.

    ``None`` means the client reported no schemas (parity stays
    ``not_supplied``).  Every entry must be a JSON object under a valid tool
    name, within count/aggregate-size bounds, mirroring the tool-name rules.
    ``max_bytes`` is the per-call cap by default; callers re-validating an
    already-validated session-accumulated set (which may legitimately exceed
    the per-call cap) pass ``MAX_ACCUMULATED_CLIENT_VISIBLE_SCHEMA_BYTES``
    instead.  The count cap is shared by both paths.
    """

    if schemas is None:
        return None
    if not isinstance(schemas, dict):
        raise ValueError("client_visible_schemas must be an object")
    if len(schemas) > MAX_CLIENT_VISIBLE_SCHEMAS:
        raise ValueError(
            f"client_visible_schemas exceed maximum count {MAX_CLIENT_VISIBLE_SCHEMAS}"
        )
    total_bytes = 0
    normalized: dict[str, dict[str, Any]] = {}
    for name, schema in schemas.items():
        if not isinstance(name, str) or _TOOL_NAME_RE.fullmatch(name) is None:
            raise ValueError(f"invalid tool name: {name!r}")
        if not isinstance(schema, dict):
            raise ValueError(f"client_visible_schemas[{name!r}] must be an object")
        encoded = repr(schema).encode("utf-8")
        total_bytes += len(encoded)
        if total_bytes > max_bytes:
            raise ValueError(f"client_visible_schemas exceed {max_bytes} aggregate bytes")
        normalized[name] = schema
    return normalized


def _schema_repr_bytes(schema: dict[str, Any]) -> int:
    return len(repr(schema).encode("utf-8"))


def record_client_visible_schemas(
    lifecycle_owner: object,
    auth_identity: str,
    toolset_hash: str,
    schemas: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Merge one validated schema chunk into the session-bound accumulated set.

    Each chunk is already validated per-call by
    :func:`normalize_client_visible_schemas` (count + 64 KiB caps); the
    accumulated set is bounded separately by ``MAX_CLIENT_VISIBLE_SCHEMAS``
    distinct tools and ``MAX_ACCUMULATED_CLIENT_VISIBLE_SCHEMA_BYTES`` bytes.
    A chunk under a different auth identity or server toolset hash discards
    the previous set first — schemas attested against a different server
    surface must never be compared against the current one.  A chunk that
    would breach the accumulated bounds raises before any state write.
    Returns a copy of the full accumulated set.
    """

    if lifecycle_owner is None:
        raise ValueError("lifecycle_owner is required")
    if not isinstance(auth_identity, str) or not auth_identity:
        raise ValueError("auth_identity is required")
    if not isinstance(toolset_hash, str) or not toolset_hash:
        raise ValueError("toolset_hash is required")
    if not isinstance(schemas, dict) or not schemas:
        raise ValueError("schemas must be a non-empty object")
    with _SESSION_SCHEMA_ATTESTATIONS_LOCK:
        existing = _SESSION_SCHEMA_ATTESTATIONS.get(lifecycle_owner)
        if existing is not None and (existing[0] != auth_identity or existing[1] != toolset_hash):
            existing = None
        merged: dict[str, dict[str, Any]] = (
            copy.deepcopy(existing[2]) if existing is not None else {}
        )
        merged.update(copy.deepcopy(schemas))
        if len(merged) > MAX_CLIENT_VISIBLE_SCHEMAS:
            raise ValueError(
                f"accumulated client_visible_schemas exceed maximum count "
                f"{MAX_CLIENT_VISIBLE_SCHEMAS}"
            )
        if sum(_schema_repr_bytes(schema) for schema in merged.values()) > (
            MAX_ACCUMULATED_CLIENT_VISIBLE_SCHEMA_BYTES
        ):
            raise ValueError(
                f"accumulated client_visible_schemas exceed "
                f"{MAX_ACCUMULATED_CLIENT_VISIBLE_SCHEMA_BYTES} aggregate bytes"
            )
        _SESSION_SCHEMA_ATTESTATIONS[lifecycle_owner] = (auth_identity, toolset_hash, merged)
        return copy.deepcopy(merged)


def load_accumulated_client_visible_schemas(
    lifecycle_owner: object | None,
    auth_identity: str | None,
    toolset_hash: str | None,
) -> dict[str, dict[str, Any]] | None:
    """Load the accumulated schema set only if still bound to the current identity/toolset."""

    if lifecycle_owner is None or auth_identity is None or toolset_hash is None:
        return None
    with _SESSION_SCHEMA_ATTESTATIONS_LOCK:
        entry = _SESSION_SCHEMA_ATTESTATIONS.get(lifecycle_owner)
        if entry is None:
            return None
        if entry[0] != auth_identity or entry[1] != toolset_hash:
            # Stale entry: the identity/toolset it was bound to is gone.
            # Drop it now so a hash/identity change without a new chunk
            # does not leave an orphaned set behind.
            _SESSION_SCHEMA_ATTESTATIONS.pop(lifecycle_owner, None)
            return None
        return copy.deepcopy(entry[2])


def _canonical_type(spec: Any) -> Any:
    """Normalize JSON Schema type spellings: ``anyOf``/``oneOf`` of a type
    plus ``null`` and list-form types all collapse to the same type set."""

    if isinstance(spec, dict):
        for keyword in ("anyOf", "oneOf"):
            variants = spec.get(keyword)
            if isinstance(variants, list) and variants:
                types: set[str] = set()
                for variant in variants:
                    if isinstance(variant, dict) and isinstance(variant.get("type"), str):
                        types.add(variant["type"])
                if types:
                    return sorted(types)
        if isinstance(spec.get("type"), list):
            return sorted({t for t in spec["type"] if isinstance(t, str)})
        if isinstance(spec.get("type"), str):
            return [spec["type"]]
    return None


def canonical_schema(schema: Any) -> Any:
    """Reduce a JSON Schema to the parts that define callable behavior.

    Descriptions, titles and examples are prose, not contract: a client
    rewording a description is not drift.  Property order, ``required``
    order, enum order and nullable spellings are normalized; property
    names, types, requiredness, enums and defaults are preserved.
    """

    if isinstance(schema, dict):
        if "properties" in schema and isinstance(schema["properties"], dict):
            return {
                "type": _canonical_type(schema) or schema.get("type"),
                "properties": {
                    name: canonical_schema(spec)
                    for name, spec in sorted(schema["properties"].items())
                },
                "required": sorted({r for r in schema.get("required", []) if isinstance(r, str)}),
            }
        # A nullable/union spelling made only of bare type variants is
        # exactly its type set; keep the remaining keys (default, enum, ...).
        union_key = next(
            (k for k in ("anyOf", "oneOf") if isinstance(schema.get(k), list) and schema[k]),
            None,
        )
        if union_key is not None and all(
            isinstance(v, dict) and set(v) <= {"type", "description", "title"}
            for v in schema[union_key]
        ):
            result = {"type": _canonical_type(schema)}
            for key in sorted(schema):
                if key in _NON_CANONICAL_KEYS or key in ("anyOf", "oneOf", "type"):
                    continue
                if key == "enum" and isinstance(schema[key], list):
                    result[key] = sorted(schema[key], key=repr)
                else:
                    result[key] = canonical_schema(schema[key])
            return result
        result = {}
        for key in sorted(schema):
            if key in _NON_CANONICAL_KEYS:
                continue
            if key == "enum" and isinstance(schema[key], list):
                result[key] = sorted(schema[key], key=repr)
            elif key == "type":
                result[key] = _canonical_type(schema)
            else:
                result[key] = canonical_schema(schema[key])
        return result
    if isinstance(schema, list):
        return [canonical_schema(item) for item in schema]
    return schema


def _schema_properties(schema: dict[str, Any]) -> dict[str, Any]:
    properties = schema.get("properties")
    return properties if isinstance(properties, dict) else {}


def _schema_required(schema: dict[str, Any]) -> set[str]:
    required = schema.get("required")
    return {r for r in required if isinstance(r, str)} if isinstance(required, list) else set()


def _spec_enum(spec: Any) -> list[Any] | None:
    if isinstance(spec, dict) and isinstance(spec.get("enum"), list):
        return sorted(spec["enum"], key=repr)
    return None


def _drift_entry(
    tool: str, parameter: str | None, field: str, server: Any, client: Any
) -> dict[str, Any]:
    return {
        "tool": tool,
        "parameter": parameter,
        "field": field,
        "server": server,
        "client": client,
    }


def diff_client_schemas(
    server_schemas: dict[str, dict[str, Any]],
    client_schemas: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Parameter-level diff of server vs client-reported callable schemas.

    Reports, per tool: missing/extra parameters, type, requiredness, enum
    and default drift.  Purely descriptive: callers render it as diagnostics
    and never gate registration or mutation on it.
    """

    drift: list[dict[str, Any]] = []
    for tool in sorted(server_schemas):
        server = server_schemas[tool]
        if tool not in client_schemas:
            drift.append(_drift_entry(tool, None, "missing_in_client", server, None))
            continue
        client = client_schemas[tool]
        server_props = _schema_properties(server)
        client_props = _schema_properties(client)
        for name in sorted(set(server_props) | set(client_props)):
            if name not in client_props:
                drift.append(
                    _drift_entry(tool, name, "missing_in_client", server_props[name], None)
                )
                continue
            if name not in server_props:
                drift.append(_drift_entry(tool, name, "extra_in_client", None, client_props[name]))
                continue
            server_spec = server_props[name]
            client_spec = client_props[name]
            if _canonical_type(server_spec) != _canonical_type(client_spec):
                drift.append(
                    _drift_entry(
                        tool,
                        name,
                        "type",
                        _canonical_type(server_spec),
                        _canonical_type(client_spec),
                    )
                )
            server_required = name in _schema_required(server)
            client_required = name in _schema_required(client)
            if server_required != client_required:
                drift.append(_drift_entry(tool, name, "required", server_required, client_required))
            if _spec_enum(server_spec) != _spec_enum(client_spec):
                drift.append(
                    _drift_entry(
                        tool, name, "enum", _spec_enum(server_spec), _spec_enum(client_spec)
                    )
                )
            if isinstance(server_spec, dict) and isinstance(client_spec, dict):
                server_default = server_spec.get("default", _MISSING)
                client_default = client_spec.get("default", _MISSING)
                if server_default is _MISSING or client_default is _MISSING:
                    if server_default is not client_default:
                        drift.append(
                            _drift_entry(
                                tool,
                                name,
                                "default",
                                None if server_default is _MISSING else server_default,
                                None if client_default is _MISSING else client_default,
                            )
                        )
                elif server_default != client_default:
                    drift.append(
                        _drift_entry(tool, name, "default", server_default, client_default)
                    )
    return drift


class _Missing:
    pass


_MISSING = _Missing()


def schema_parity_report(
    server_schemas: dict[str, dict[str, Any]],
    client_schemas: dict[str, dict[str, Any]] | None,
) -> dict[str, Any]:
    """Summarize schema parity for tools the client actually reported.

    ``not_supplied`` when the client sent no schemas at all; ``unknown``
    when it reported only some tools (omission proves nothing about the
    rest); ``ok``/``drift`` when every server tool has a client schema.
    """

    if client_schemas is None:
        return {"status": "not_supplied", "checked_tools": [], "drift": []}
    checked = sorted(set(server_schemas) & set(client_schemas))
    unknown = sorted(set(server_schemas) - set(client_schemas))
    drift = diff_client_schemas(
        {name: server_schemas[name] for name in checked},
        {name: client_schemas[name] for name in checked},
    )
    report: dict[str, Any] = {
        # Drift on a checked tool is already actionable evidence; unknown
        # only describes the tools not reported at all.
        "status": "drift" if drift else ("unknown" if unknown else "ok"),
        "checked_tools": checked,
        "drift": drift,
    }
    if unknown:
        report["unknown_tools"] = unknown
    return report


def normalize_client_toolset_hash(value: str | None) -> str | None:
    """Bound and validate a client-reported toolset hash.

    ``None`` means the client did not know (or did not supply) the toolset hash
    its external catalog was built from, which is rendered as ``unproven`` -- an
    honest "cannot tell" rather than a false ``current`` or ``stale``.  Anything
    else must be a ``sha256:<64 lowercase hex>`` string; malformed or oversized
    input raises before any state write, mirroring the tool-name rules.
    """

    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("client catalog toolset hash must be a string")
    if len(value.encode("utf-8")) > MAX_CLIENT_TOOLSET_HASH_BYTES:
        raise ValueError("client catalog toolset hash exceeds size limit")
    if _TOOLSET_HASH_RE.fullmatch(value) is None:
        raise ValueError("client catalog toolset hash must match sha256:<64 lowercase hex>")
    return value


def build_catalog_refresh_contract(
    *,
    server_toolset_hash: str | None,
    client_catalog_toolset_hash: str | None,
    session_bound_reported_mismatch: bool = False,
    session_bound_reported_schema_mismatch: bool = False,
) -> dict[str, Any]:
    """Type a client catalog against the live server surface.

    Returns a ``current`` / ``stale`` / ``unproven`` state and, when stale, a
    safe refresh action.  This is diagnostic only: it never gates a server-side
    mutation, never filters ``tools/list``, and never re-registers anything.
    A long-lived client whose catalog was built from an older build/toolset hash
    can therefore detect staleness explicitly instead of inferring it from an
    empty diff, and refresh by re-running ``tools/list`` (the server registers
    its full surface at startup, so no server-side reconnect is required).
    """

    if server_toolset_hash is None or client_catalog_toolset_hash is None:
        state = "unproven"
        stale = False
    elif client_catalog_toolset_hash == server_toolset_hash:
        state = "current"
        stale = False
    else:
        state = "stale"
        stale = True

    # An authenticated session-bound, *client-reported* complete names list
    # can demonstrate a missing callable tool even when the client cannot
    # supply its own catalog's historical hash.  That is a reason to request
    # a client tools/list refresh, never proof of stale auth or a server-side
    # mutation precondition.  Preserve "unproven" hash state in that case.
    refresh_required = (
        stale
        or bool(session_bound_reported_mismatch)
        or bool(session_bound_reported_schema_mismatch)
    )
    refresh_reason = (
        "toolset_hash_mismatch"
        if stale
        else "session_bound_reported_name_mismatch"
        if session_bound_reported_mismatch
        else "session_bound_reported_schema_mismatch"
        if session_bound_reported_schema_mismatch
        else None
    )

    return {
        "catalog_state": state,
        "server_toolset_hash": server_toolset_hash,
        "client_catalog_toolset_hash": client_catalog_toolset_hash,
        "refresh_required": refresh_required,
        "refresh_reason": refresh_reason,
        "refresh_action": {
            "method": "mcp",
            "tool": "tools/list",
            "transport": "streamable-http",
            "server_side_reconnect_required": False,
        },
        "note": (
            "A stale catalog means the client-supplied toolset hash differs from "
            "the current server toolset hash. Re-run mcp tools/list to obtain the "
            "current callable surface; the server registers its full surface at "
            "startup, so no server-side reconnect is required. Diagnostic only: "
            "this never gates a server mutation. A complete session-bound "
            "client-reported tool-name mismatch also requests tools/list even "
            "without a client catalog hash; that report remains unverified."
        ),
    }


def record_session_attestation(
    lifecycle_owner: object,
    auth_identity: str,
    toolset_hash: str,
    names: list[str],
    complete: bool,
) -> ClientSurfaceAttestation:
    """Store a validated attestation under the server-created lifecycle object."""

    if lifecycle_owner is None:
        raise ValueError("lifecycle_owner is required")
    if not isinstance(auth_identity, str) or not auth_identity:
        raise ValueError("auth_identity is required")
    if not isinstance(toolset_hash, str) or not toolset_hash:
        raise ValueError("toolset_hash is required")
    normalized = normalize_client_visible_tool_names(names)
    attestation = ClientSurfaceAttestation(
        auth_identity=auth_identity,
        toolset_hash=toolset_hash,
        names=normalized,
        complete=bool(complete),
    )
    _SESSION_ATTESTATIONS[lifecycle_owner] = attestation
    return attestation


def load_session_attestation(
    lifecycle_owner: object | None,
    auth_identity: str | None,
    toolset_hash: str | None,
) -> ClientSurfaceAttestation | None:
    """Load only an attestation still bound to the current identity/toolset."""

    if lifecycle_owner is None or auth_identity is None or toolset_hash is None:
        return None
    attestation = _SESSION_ATTESTATIONS.get(lifecycle_owner)
    if attestation is None:
        return None
    if attestation.auth_identity != auth_identity or attestation.toolset_hash != toolset_hash:
        return None
    return attestation


def tool_list_refresh_notification_sent(
    lifecycle_owner: object | None,
    toolset_hash: str | None,
) -> bool:
    """Return whether this lifecycle already received a refresh cue for this toolset."""

    if lifecycle_owner is None or not isinstance(toolset_hash, str) or not toolset_hash:
        return False
    return _SESSION_TOOL_LIST_REFRESH_HASHES.get(lifecycle_owner) == toolset_hash


def record_tool_list_refresh_notification(
    lifecycle_owner: object,
    toolset_hash: str,
) -> None:
    """Record one successfully delivered refresh cue for a lifecycle/toolset pair."""

    if lifecycle_owner is None:
        raise ValueError("lifecycle_owner is required")
    if not isinstance(toolset_hash, str) or not toolset_hash:
        raise ValueError("toolset_hash is required")
    _SESSION_TOOL_LIST_REFRESH_HASHES[lifecycle_owner] = toolset_hash


def clear_session_attestation(lifecycle_owner: object) -> None:
    """Forget one lifecycle's client observation and refresh-notification state."""

    _SESSION_ATTESTATIONS.pop(lifecycle_owner, None)
    _SESSION_TOOL_LIST_REFRESH_HASHES.pop(lifecycle_owner, None)
    with _SESSION_SCHEMA_ATTESTATIONS_LOCK:
        _SESSION_SCHEMA_ATTESTATIONS.pop(lifecycle_owner, None)


def clear_all_attestations_for_tests() -> None:
    """Reset process-local test state."""

    _SESSION_ATTESTATIONS.clear()
    _SESSION_TOOL_LIST_REFRESH_HASHES.clear()
    with _SESSION_SCHEMA_ATTESTATIONS_LOCK:
        _SESSION_SCHEMA_ATTESTATIONS.clear()


def evaluate_required_guards(
    attestation: ClientSurfaceAttestation | None,
    required_guard_tools: tuple[str, ...],
) -> dict[str, Any]:
    """Evaluate only explicitly declared call-context guard requirements.

    Results deliberately use "reported" wording because the external catalog
    is client-supplied and never independently verified by this server.
    """

    required = normalize_required_guard_tool_names(list(required_guard_tools))
    if not required:
        return {
            "status": "no_dependency",
            "required": [],
            "reported_present": [],
            "reported_absent": [],
            "unknown": [],
        }

    if attestation is None:
        return {
            "status": "unknown",
            "required": list(required),
            "reported_present": [],
            "reported_absent": [],
            "unknown": list(required),
        }

    reported = set(attestation.names)
    present = [name for name in required if name in reported]
    omitted = [name for name in required if name not in reported]
    if attestation.complete:
        absent = omitted
        unknown: list[str] = []
        status = "reported_absent" if absent else "reported_present"
    else:
        absent = []
        unknown = omitted
        status = "unknown" if unknown else "reported_present"

    return {
        "status": status,
        "required": list(required),
        "reported_present": present,
        "reported_absent": absent,
        "unknown": unknown,
    }
