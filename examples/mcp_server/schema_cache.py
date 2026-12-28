"""Session-bound, fail-closed conditional schema ETags for MCP discovery.

This is a server-side opt-in contract. The external MCP client owns its cached
schema. No cache token can skip server authorization or be reused across a
different authenticated lifecycle, build, registry snapshot or Gateway state.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import weakref
from collections.abc import Awaitable, Callable
from inspect import isawaitable
from threading import Lock
from typing import Any

_ETAG_RE = re.compile(r"sha256:[0-9a-f]{64}\Z")
_PROCESS_KEY = secrets.token_bytes(32)
# Weak lifecycle keys keep historical session data bounded to active sessions.
# A changed auth/build/toolset/plane observation rotates the nonce even if the
# original value later returns (e.g. ready -> starting -> ready).
_SESSION_STATES: weakref.WeakKeyDictionary[object, tuple[bytes, tuple[str | None, ...]]] = (
    weakref.WeakKeyDictionary()
)
_SESSION_STATE_LOCK = Lock()

# Session-scoped cache of the native ``tools/list`` contract, keyed by the
# same weak lifecycle owner as the ETag leases above. An entry is reusable
# only while (build_id, plane_state, toolset_hash) is unchanged; any change
# replaces the entry and rotates the nonce, so a lease observed before a
# transition can never be reinstated by a later return to identical values.
# This cache never gates authorization: it only decides whether a *fresh*
# server-side list may be reused, and any doubt (missing/invalid key parts,
# unknown build, non-ready plane) drops the entry and forces a rebuild.
#
# Known limitations (intentional, documented rather than fixed here):
# - Auth identity is deliberately NOT part of the key: ``tools/list`` is a
#   metadata-only listing (names/schemas), and authorization is enforced in
#   ``call_tool``. The key must not be read as an authorization decision.
# - There is no singleflight: two parallel misses for the same owner may
#   both build. The write-back nonce check below keeps the last build
#   from overwriting a newer reservation, so the result is at most a
#   duplicate build, never a stale entry.
_TOOLS_LIST_CACHE: weakref.WeakKeyDictionary[object, tuple[bytes, tuple[str | None, ...], Any]] = (
    weakref.WeakKeyDictionary()
)
_TOOLS_LIST_CACHE_LOCK = Lock()


def validate_conditional_etag(value: str | None) -> str | None:
    """Reject arbitrary ETags instead of reflecting them into responses."""
    if value is None:
        return None
    if type(value) is not str or len(value) != 71 or _ETAG_RE.fullmatch(value) is None:
        raise ValueError("if_schema_etag must be sha256:<64 lowercase hex>")
    return value


def schema_etag(
    *,
    lifecycle_owner: object | None,
    auth_identity: str | None,
    build_sha: str | None,
    plane_state: str | None,
    toolset_hash: str | None,
    request: dict[str, Any],
    catalog: dict[str, Any],
) -> str | None:
    """Produce a token only for a proven, ready authenticated MCP lifecycle.

    The token contains no raw identity or service URL and is intentionally
    different for different lifecycle objects even if scopes/schemas match.
    Weak keys prevent old lifecycles from becoming an unbounded global cache.
    """
    if lifecycle_owner is None:
        return None
    # Observe invalid states as well: a later return to an identical "ready"
    # value must not reinstate the lease that predates the transition.
    observed = (
        auth_identity if isinstance(auth_identity, str) else None,
        build_sha if isinstance(build_sha, str) else None,
        plane_state if isinstance(plane_state, str) else None,
        toolset_hash if isinstance(toolset_hash, str) else None,
    )
    try:
        with _SESSION_STATE_LOCK:
            prior = _SESSION_STATES.get(lifecycle_owner)
            if prior is None or prior[1] != observed:
                nonce = secrets.token_bytes(32)
                _SESSION_STATES[lifecycle_owner] = (nonce, observed)
            else:
                nonce = prior[0]
    except TypeError:
        # Non-weakrefable/unhashable lifecycle cannot receive a safe lease.
        return None
    if (
        not isinstance(auth_identity, str)
        or not auth_identity
        or not isinstance(build_sha, str)
        or re.fullmatch(r"[0-9a-f]{40}", build_sha) is None
        or plane_state != "ready"
        or not isinstance(toolset_hash, str)
        or _ETAG_RE.fullmatch(toolset_hash) is None
    ):
        return None

    payload = json.dumps(
        {
            "v": 1,
            "auth": auth_identity,
            "session": nonce.hex(),
            "build": build_sha,
            "plane": plane_state,
            "toolset": toolset_hash,
            "request": request,
            "catalog": catalog,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return "sha256:" + hmac.new(_PROCESS_KEY, payload, hashlib.sha256).hexdigest()


def _valid_cache_key(
    *, build_id: str | None, plane_state: str | None, toolset_hash: str | None
) -> bool:
    """A cache key is usable only for a proven, ready, fixed release."""
    return (
        isinstance(build_id, str)
        and re.fullmatch(r"[0-9a-f]{40}", build_id) is not None
        and plane_state == "ready"
        and isinstance(toolset_hash, str)
        and _ETAG_RE.fullmatch(toolset_hash) is not None
    )


def tools_list_cache_key(
    *, build_id: str | None, plane_state: str | None, toolset_hash: str | None
) -> tuple[str | None, str | None, str | None]:
    """Return the normalized (build_id, plane_state, toolset_hash) key.

    Non-string observations normalize to None, mirroring ``schema_etag``:
    an invalid observation is still recorded, so a later return to a valid
    value rotates the nonce instead of reviving the pre-transition entry.
    """
    return (
        build_id if isinstance(build_id, str) else None,
        plane_state if isinstance(plane_state, str) else None,
        toolset_hash if isinstance(toolset_hash, str) else None,
    )


async def cached_tools_list(
    lifecycle_owner: object | None,
    *,
    build_id: str | None,
    plane_state: str | None,
    toolset_hash: str | None,
    builder: Callable[[], Any | Awaitable[Any]],
) -> tuple[Any, bool]:
    """Return ``(tools, reused)`` for the native ``tools/list`` contract.

    The builder runs on a miss (first sight, key change, explicit
    invalidation, or an unusable key) and its result is stored only for a
    valid key. A hit returns a shallow copy of the stored list without
    calling the builder, but only while the key is unchanged; any change —
    build, plane, or toolset — rebuilds. Auth is never consulted here:
    ``tools/list`` is metadata-only and authorization is enforced in
    ``call_tool``; an unauthenticated or unbound owner always rebuilds.
    The write-back is guarded by the reservation nonce captured under the
    lock: if the entry was invalidated or superseded while the builder
    ran, the stale result is discarded instead of resurrecting it.
    """
    key = tools_list_cache_key(
        build_id=build_id, plane_state=plane_state, toolset_hash=toolset_hash
    )
    try:
        with _TOOLS_LIST_CACHE_LOCK:
            prior = _TOOLS_LIST_CACHE.get(lifecycle_owner) if lifecycle_owner is not None else None
            if (
                prior is not None
                and prior[1] == key
                and prior[2] is not None
                and _valid_cache_key(build_id=key[0], plane_state=key[1], toolset_hash=key[2])
            ):
                return (list(prior[2]) if isinstance(prior[2], list) else prior[2]), True
            if prior is None or prior[1] != key:
                nonce = secrets.token_bytes(32)
                _TOOLS_LIST_CACHE[lifecycle_owner] = (nonce, key, None)
            else:
                nonce = prior[0]
            _TOOLS_LIST_CACHE[lifecycle_owner] = (nonce, key, None)
    except TypeError:
        # Non-weakrefable/unhashable lifecycle cannot receive a safe entry.
        result = builder()
        if isawaitable(result):
            result = await result
        return result, False
    result = builder()
    if isawaitable(result):
        result = await result
    if _valid_cache_key(build_id=key[0], plane_state=key[1], toolset_hash=key[2]):
        try:
            with _TOOLS_LIST_CACHE_LOCK:
                # Fencing: write back only if the reservation taken under
                # the lock at entry is still the live entry (same nonce,
                # same key). An invalidation or a newer reservation during
                # the unlocked build must not be overwritten by this
                # stale result; the next call rebuilds from the live
                # registry instead.
                current = _TOOLS_LIST_CACHE.get(lifecycle_owner)
                if current is not None and current[0] == nonce and current[1] == key:
                    # Store a copy so callers never hold the cached object
                    # itself; hits return a copy for the same reason.
                    _TOOLS_LIST_CACHE[lifecycle_owner] = (
                        nonce,
                        key,
                        list(result) if isinstance(result, list) else result,
                    )
        except TypeError:
            pass
    return result, False


def invalidate_schema_cache(
    lifecycle_owner: object | None = None,
    *,
    build_id: str | None = None,
    plane_state: str | None = None,
    toolset_hash: str | None = None,
) -> None:
    """Explicitly invalidate cached schema state for a lifecycle.

    This is the explicit counterpart to the implicit nonce rotation in
    ``schema_etag`` / ``cached_tools_list``. With a lifecycle owner it drops
    the session's ``tools/list`` entry (and rotates its ETag nonce by
    recording a sentinel observation), so the next request rebuilds even if
    the observed key is unchanged. Without an owner it drops every cached
    ``tools/list`` entry (process-wide emergency invalidation); ETag leases
    are per-lifecycle and are left to their own rotation.

    When a current ``build_id`` / ``plane_state`` / ``toolset_hash`` is
    supplied, the owner entry is recorded under that observation instead of
    being dropped, so a subsequent call with the same observation is a
    fresh (not revived) entry. Passing no observation drops the entry
    outright. Invalidation never grants or removes authorization.
    """
    if lifecycle_owner is None:
        with _TOOLS_LIST_CACHE_LOCK:
            _TOOLS_LIST_CACHE.clear()
        return
    try:
        with _TOOLS_LIST_CACHE_LOCK:
            if build_id is None and plane_state is None and toolset_hash is None:
                _TOOLS_LIST_CACHE.pop(lifecycle_owner, None)
            else:
                key = tools_list_cache_key(
                    build_id=build_id, plane_state=plane_state, toolset_hash=toolset_hash
                )
                _TOOLS_LIST_CACHE[lifecycle_owner] = (secrets.token_bytes(32), key, None)
        with _SESSION_STATE_LOCK:
            observed = (
                None,
                build_id if isinstance(build_id, str) else None,
                plane_state if isinstance(plane_state, str) else None,
                toolset_hash if isinstance(toolset_hash, str) else None,
            )
            _SESSION_STATES[lifecycle_owner] = (secrets.token_bytes(32), observed)
    except TypeError:
        # Non-weakrefable/unhashable lifecycle has no cached state to drop.
        return
