"""Opt-in MCP mail identity seam (not a registered tool or grant issuer).

Use only the SDK-owned authenticated request context, plus the durable token
record. A shared client_id or project argument is never proof of authority.
"""

from __future__ import annotations

import hashlib
import re
import time
from typing import Literal

import anyio
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken

from app.agent_mail import MailActor, MailDenied
from examples.mcp_server.oauth_provider import hash_token
from examples.mcp_server.token_store import TokenStore, _parse_expiry_epoch
from examples.mcp_server.tool_scopes import MAIL_TOKEN_PREFIX

MAIL_PROFILE = "mail-agent"
MailScope = Literal["mcp:mail:read", "mcp:mail:send"]


def mail_principal_from_token_hash(token_hash: str) -> str:
    """Derive the same grant key for an operator-selected durable record.

    This is not authorization or provisioning. The operator must select
    and validate a non-revoked, explicitly mail-scoped credential.
    """
    if not isinstance(token_hash, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", token_hash) is None:
        raise MailDenied("Mail access denied")
    return "mail-v1:" + hashlib.sha256(
        b"py-agent-mail\x00credential\x00" + token_hash.encode("ascii")
    ).hexdigest()


async def mail_actor_for_request(
    project: str, *, scope: MailScope, token_store: TokenStore,
    also_require_read: bool = False,
) -> MailActor:
    """Resolve an exact, explicitly provisioned static mail credential.

    Durable revocation is rechecked on every request. Rotation deliberately
    changes the principal and requires a separately authorized grant rebind.
    The returned actor still needs a matching MailStore project grant.
    OAuth consent-family binding is a separate, not yet enabled contract.
    """
    if scope not in ("mcp:mail:read", "mcp:mail:send"):
        raise MailDenied("Mail access denied")
    required: set[str] = {scope, "mcp:mail:read"} if also_require_read else {scope}
    principal = await validate_mail_access(get_access_token(), token_store, required=required)
    try:
        return MailActor(principal=principal, project=project)
    except Exception:
        raise MailDenied("Mail access denied") from None


async def validate_mail_access(
    access: AccessToken | None, token_store: TokenStore, *, required: set[str],
) -> str:
    """Fresh durable validation, shared by HTTP admission and tool dispatch."""
    try:
        if (
            access is None
            or not access.token.startswith(MAIL_TOKEN_PREFIX)
            or len(access.token) <= len(MAIL_TOKEN_PREFIX)
            or access.client_id != "mcp_static"
            or not access.scopes
            or not required.issubset(access.scopes)
        ):
            raise MailDenied("Mail access denied")
        token_hash = hash_token(access.token)
        entries = await anyio.to_thread.run_sync(token_store.load)
        matches = [entry for entry in entries if entry.token_hash == token_hash]
        if len(matches) != 1:
            raise MailDenied("Mail access denied")
        entry = matches[0]
        now = time.time()
        expiry = _parse_expiry_epoch(entry.expires_at)
        if (
            entry.type != "access"
            or entry.profile != MAIL_PROFILE
            or entry.client_id != access.client_id
            or entry.revoked_at is not None
            or not isinstance(entry.scopes, list)
            or not all(isinstance(item, str) for item in entry.scopes)
            or not set(entry.scopes).issubset({"mcp:mail:read", "mcp:mail:send"})
            or not entry.scopes
            or not required.issubset(entry.scopes)
            or not set(access.scopes).issubset(entry.scopes)
            or not set(access.scopes).issubset({"mcp:mail:read", "mcp:mail:send"})
            or (expiry is not None and expiry <= now)
            or (access.expires_at is not None and access.expires_at <= now)
        ):
            raise MailDenied("Mail access denied")
        return mail_principal_from_token_hash(token_hash)
    except MailDenied:
        raise
    except Exception:
        # Never disclose bearer, token-store records, parse errors or paths.
        raise MailDenied("Mail access denied") from None
