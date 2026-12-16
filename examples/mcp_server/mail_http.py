"""Dedicated mail HTTP composition seam; never mounted automatically.

The existing provider supplies opaque credential identity. Fresh durable
validation denies ordinary, mixed, revoked and unknown credentials before
SDK dispatch, including initialize and list. Tool handlers independently
recheck identity and project grants. No new token issuer, pool or listener.
"""

from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import AnyHttpUrl
from starlette.applications import Starlette

from app.agent_mail import MailDenied, MailStore
from examples.mcp_server.mail_identity import validate_mail_access
from examples.mcp_server.mail_tools import register_mail_tools
from examples.mcp_server.oauth_provider import GatewayOAuthProvider
from examples.mcp_server.token_store import TokenStore


class MailTokenVerifier:
    def __init__(self, provider: GatewayOAuthProvider, token_store: TokenStore):
        self._provider = provider
        self._token_store = token_store

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            access = await self._provider.load_access_token(token)
            await validate_mail_access(access, self._token_store, required=set())
        except MailDenied:
            return None
        except Exception:
            return None
        return access


async def build_mail_http_app(
    store: MailStore, provider: GatewayOAuthProvider, token_store: TokenStore,
    *, issuer_url: str, resource_url: str, allowed_hosts: tuple[str, ...],
    allowed_origins: tuple[str, ...] = (),
) -> Starlette:
    """Construct an isolated stateless SDK ASGI app using existing resources.

    No startup integration here. The caller must own the ASGI lifespan,
    approved host/route configuration and deployment isolation gates.
    Stateless JSON responses avoid creating persistent per-agent sessions.
    """
    if not allowed_hosts or any(not host or "*" in host for host in allowed_hosts):
        raise ValueError("Mail requires explicit allowed hosts")
    if any(not origin or "*" in origin for origin in allowed_origins):
        raise ValueError("Mail requires explicit allowed origins")
    mcp = FastMCP(
        "py-agent-mail",
        token_verifier=MailTokenVerifier(provider, token_store),
        auth=AuthSettings(
            issuer_url=AnyHttpUrl(issuer_url),
            resource_server_url=AnyHttpUrl(resource_url),
            validate_token_resource=False,
            required_scopes=None,
        ),
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=list(allowed_hosts),
            allowed_origins=list(allowed_origins),
        ),
        stateless_http=True,
        json_response=True,
        streamable_http_path="/mcp",
    )
    await register_mail_tools(mcp, store, token_store)
    return mcp.streamable_http_app()
