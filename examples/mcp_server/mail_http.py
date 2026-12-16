"""Dedicated mail HTTP composition seam; never mounted automatically.

The existing provider supplies opaque credential identity. Fresh durable
validation denies ordinary, mixed, revoked and unknown credentials before
SDK dispatch, including initialize and list. Tool handlers independently
recheck identity and project grants. No new token issuer, pool or listener.
"""

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager

from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import AnyHttpUrl
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.types import Receive, Scope, Send

from app.agent_mail import MailDenied, MailStore
from examples.mcp_server.mail_identity import validate_mail_access
from examples.mcp_server.mail_tools import register_mail_tools
from examples.mcp_server.oauth_provider import GatewayOAuthProvider
from examples.mcp_server.token_store import TokenStore

MAIL_PREFIX = "/agent-mail"
MAIL_PATH = MAIL_PREFIX + "/mcp"


def is_mail_namespace(path: str) -> bool:
    return path == MAIL_PREFIX or path.startswith(MAIL_PREFIX + "/")


class MailRouteBoundary:
    """Reserve an exact namespace, even when mail is disabled.

    The caller owns a qualified child app and its dependencies. The parent
    lifespan owns the child SDK manager. Never fall through to the generic
    forwarding proxy, and never inject a legacy credential.
    """

    def __init__(
        self, app: Starlette | None,
        *, runtime_factory: Callable[[], AbstractAsyncContextManager[Starlette]] | None = None,
    ):
        if app is not None and runtime_factory is not None:
            raise ValueError("Mail requires one resource owner")
        self._app = app
        self._runtime_factory = runtime_factory
        self._ready = False

    @asynccontextmanager
    async def lifespan(self):
        async with AsyncExitStack() as stack:
            try:
                if self._runtime_factory is not None:
                    self._app = await stack.enter_async_context(self._runtime_factory())
                if self._app is not None:
                    await stack.enter_async_context(self._app.router.lifespan_context(self._app))
                    self._ready = True
                yield
            finally:
                self._ready = False
                if self._runtime_factory is not None:
                    self._app = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("path") != MAIL_PATH or (
            self._app is None and self._runtime_factory is None
        ):
            await JSONResponse({"error": "not_found"}, status_code=404)(scope, receive, send)
            return
        if not self._ready or self._app is None:
            await JSONResponse({"error": "mail_unavailable"}, status_code=503)(scope, receive, send)
            return
        # The dedicated stateless transport needs no query parameters.
        # Reject them rather than allowing a query credential fallback.
        if scope.get("query_string"):
            await JSONResponse({"error": "invalid_mail_request"}, status_code=400)(
                scope, receive, send,
            )
            return
        auth_headers = [
            value for name, value in scope.get("headers", [])
            if name.lower() == b"authorization"
        ]
        if len(auth_headers) > 1:
            await JSONResponse({"error": "invalid_mail_request"}, status_code=400)(
                scope, receive, send,
            )
            return
        # Preserve the client's real Authorization/Host/Origin; only the
        # internal SDK path changes. Resource metadata is supplied by the
        # dedicated app configuration, not reconstructed from the request.
        child_scope = {**scope, "path": "/mcp", "raw_path": b"/mcp", "root_path": ""}
        await self._app(child_scope, receive, send)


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
