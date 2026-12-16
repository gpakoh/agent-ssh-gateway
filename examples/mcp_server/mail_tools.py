"""Explicit mail-only MCP tool registration seam.

The production registry and proxy still deny mail capabilities. This module
does not register anything on import, start a listener, or provision grants.
An operator-qualified transport must supply the existing store and token
store; an isolated FastMCP instance is used for protocol qualification.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult
from pydantic import BaseModel, ConfigDict, Field
from tool_results import tool_error, tool_success

from app.agent_mail import MailConflict, MailDenied, MailStore, MailView, SendMail
from examples.mcp_server.mail_identity import mail_actor_for_request
from examples.mcp_server.mcp_infra.tool_registry import _envelope_to_call_tool_result
from examples.mcp_server.token_store import TokenStore


class ProjectRequest(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")
    project: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")


class InboxRequest(ProjectRequest):
    after_sequence: int = Field(default=0, ge=0, le=2**63 - 1)
    limit: int = Field(default=20, ge=1, le=50)


class MessageRequest(ProjectRequest):
    message_id: str = Field(pattern=r"^[0-9a-f]{32}$")


class AckRequest(MessageRequest):
    read_only: bool = False


class SendRequest(ProjectRequest):
    message: SendMail


class SummaryRequest(ProjectRequest):
    sender_limit: int = Field(default=5, ge=1, le=10)


MAIL_TOOLS = frozenset({
    "mail_inbox", "mail_open", "mail_send", "mail_reply", "mail_ack", "mail_summary",
})


def _receipt(message: MailView) -> dict[str, Any]:
    # Metadata-only listings/receipts. Full body requires explicit open.
    return message.model_dump(mode="json", exclude={"body"})


class _InvalidMailOperation(ValueError):
    """Known input error raised before any store mutation."""


async def _call(
    tool: str, operation: Callable[[], Awaitable[Any]], *, write: bool = False,
) -> CallToolResult:
    try:
        result = await operation()
    except MailDenied:
        envelope = tool_error(tool, "POLICY_DENIED", "Mail access denied", retryable=False)
    except MailConflict:
        envelope = tool_error(tool, "ALREADY_EXISTS", "Mail request key conflict", retryable=False)
    except _InvalidMailOperation:
        envelope = tool_error(tool, "INVALID_INPUT", "Invalid mail request", retryable=False)
    except Exception:
        # Never serialize a SQL exception, request body, or token-store path.
        # A transport/DB error at commit is not proof of no mutation.
        envelope = tool_error(
            tool, "MUTATION_OUTCOME_UNKNOWN" if write else "SOURCE_UNAVAILABLE",
            (
                "Mail outcome unknown; inspect receipt before repeating acknowledgement"
                if tool == "mail_ack" else
                "Mail outcome unknown; reconcile with original request key" if write else "Mail unavailable"
            ),
            retryable=False,
        )
    else:
        envelope = tool_success(tool, result, source="postgres")
    return _envelope_to_call_tool_result(envelope)


async def register_mail_tools(
    mcp: FastMCP, store: MailStore, token_store: TokenStore,
) -> None:
    """Register only on an empty, dedicated MCP toolset.

    No mixed general-purpose registry, implicit authentication, global
    token fallback, or registration on import. Real exposure additionally
    needs the deployment isolation and credential-issuance gates.
    """
    if await mcp.list_tools():
        raise ValueError("Mail toolset must be empty")

    @mcp.tool(name="mail_inbox")
    async def inbox(request: InboxRequest) -> CallToolResult:
        """List bounded incoming message metadata, without acknowledging."""
        async def run():
            actor = await mail_actor_for_request(request.project, scope="mcp:mail:read", token_store=token_store)
            rows = await store.inbox(actor, after_sequence=request.after_sequence, limit=request.limit)
            return {
                "messages": [_receipt(row) for row in rows],
                "next_sequence": rows[-1].sequence if rows else request.after_sequence,
                "page_full": len(rows) == request.limit,
            }
        return await _call("mail_inbox", run)

    @mcp.tool(name="mail_open")
    async def open_message(request: MessageRequest) -> CallToolResult:
        """Open one participating project's message without marking it read."""
        async def run():
            actor = await mail_actor_for_request(request.project, scope="mcp:mail:read", token_store=token_store)
            return (await store.open_message(actor, request.message_id)).model_dump(mode="json")
        return await _call("mail_open", run)

    @mcp.tool(name="mail_send")
    async def send(request: SendRequest) -> CallToolResult:
        """Send a new message with a caller-chosen stable request key."""
        async def run():
            actor = await mail_actor_for_request(request.project, scope="mcp:mail:send", token_store=token_store)
            if request.message.reply_to is not None:
                raise _InvalidMailOperation("Use mail_reply")
            return _receipt(await store.send(actor, request.message))
        return await _call("mail_send", run, write=True)

    @mcp.tool(name="mail_reply")
    async def reply(request: SendRequest) -> CallToolResult:
        """Reply to an incoming message; requires both read and send."""
        async def run():
            actor = await mail_actor_for_request(
                request.project, scope="mcp:mail:send", token_store=token_store, also_require_read=True,
            )
            if request.message.reply_to is None:
                raise _InvalidMailOperation("Reply target required")
            return _receipt(await store.send(actor, request.message))
        return await _call("mail_reply", run, write=True)

    @mcp.tool(name="mail_ack")
    async def acknowledge(request: AckRequest) -> CallToolResult:
        """Explicit recipient read/ack; never accepts an engineering task."""
        async def run():
            actor = await mail_actor_for_request(request.project, scope="mcp:mail:read", token_store=token_store)
            return _receipt(await store.acknowledge(actor, request.message_id, read_only=request.read_only))
        return await _call("mail_ack", run, write=True)

    @mcp.tool(name="mail_summary")
    async def summary(request: SummaryRequest) -> CallToolResult:
        """Return exact unread count and a bounded sender list."""
        async def run():
            actor = await mail_actor_for_request(request.project, scope="mcp:mail:read", token_store=token_store)
            return (await store.unread_summary(actor, sender_limit=request.sender_limit)).model_dump(mode="json")
        return await _call("mail_summary", run)
