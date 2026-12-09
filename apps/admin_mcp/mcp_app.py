"""
/mcp: the connector's MCP endpoint — Streamable HTTP, stateless, JSON
responses — built on the official SDK's low-level ``Server`` (mcp 2.3.0).

Wired in core/asgi.py: an http request for /mcp (or /mcp/) comes here while
ADMIN_MCP_ENABLED is on; everything else goes to Django unchanged.

Layers, outermost first:

1. ``AuthenticationMiddleware`` with the SDK's ``BearerAuthBackend`` and our
   ``DjangoTokenVerifier``: the token is looked up by its SHA-256 (not
   revoked, not expired, user still allowed) and ``scope["user"]`` becomes an
   ``AuthenticatedUser`` carrying an ``AccessToken`` whose ``subject`` is the
   user id. That scope travels with THIS request only, so two concurrent calls
   from two people never see each other's user.
2. ``_require_bearer``: no valid token → 401 with ``WWW-Authenticate: Bearer
   resource_metadata="…"`` (plus ``error="invalid_token"`` when a token was
   sent), which is what starts the client's sign-in.
3. The session manager, started lazily (see ``_LoopState``).

The handlers read the caller from ``ctx.request`` — the Starlette Request of
the HTTP call being answered — never from a global.
"""

import asyncio
import logging
import threading
import weakref

from asgiref.sync import sync_to_async
from django.db import close_old_connections
from mcp import types
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser, BearerAuthBackend
from mcp.server.auth.provider import AccessToken
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from starlette.middleware.authentication import AuthenticationMiddleware

from apps.admin_mcp import conf
from apps.admin_mcp.tools import REGISTRY, Caller, ordered_specs, run_tool
from apps.admin_mcp.tools.base import env_line

logger = logging.getLogger(__name__)

SERVER_VERSION = "1.0"

INSTRUCTIONS = (
    "Goatza admin connector — {ENV} database. Call `guide` once at the start of "
    "a chat. Every write tool previews by default (commit=false): show the person "
    "the preview and only call again with commit=true after they agree. Never "
    "invent media URLs; use the inbox helpers."
)


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------


class DjangoTokenVerifier:
    """The SDK's TokenVerifier protocol over our OAuthToken table."""

    async def verify_token(self, token: str) -> AccessToken | None:
        return await sync_to_async(self._verify, thread_sensitive=False)(token)

    @staticmethod
    def _verify(token):
        from apps.admin_mcp.services import oauth_service

        close_old_connections()
        try:
            row = oauth_service.verify_access_token(token)
            if row is None:
                return None
            return AccessToken(
                token=token,
                client_id=row.client.client_id,
                scopes=[s for s in (row.scope or conf.SCOPE).split() if s],
                expires_at=int(row.access_expires_at.timestamp()),
                resource=conf.public_url(),
                subject=str(row.user_id),
                claims={"token_id": str(row.pk), "client_name": row.client.client_name},
            )
        except Exception:
            logger.exception("admin_mcp | token verification failed")
            return None
        finally:
            close_old_connections()


def _sent_bearer(scope) -> bool:
    for key, value in scope.get("headers") or ():
        if key.lower() == b"authorization" and value[:7].lower() == b"bearer ":
            return True
    return False


async def _unauthorized(scope, send):
    parts = [f'resource_metadata="{conf.resource_metadata_url()}"']
    body = b'{"error": "unauthorized", "error_description": "Sign in to use the admin connector."}'
    if _sent_bearer(scope):
        parts.insert(0, 'error="invalid_token"')
        body = b'{"error": "invalid_token", "error_description": "The access token is invalid or expired."}'
    await send({
        "type": "http.response.start",
        "status": 401,
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
            (b"www-authenticate", ("Bearer " + ", ".join(parts)).encode()),
            (b"cache-control", b"no-store"),
        ],
    })
    await send({"type": "http.response.body", "body": body})


async def _not_found(send):
    body = b"Not Found"
    await send({
        "type": "http.response.start",
        "status": 404,
        "headers": [(b"content-type", b"text/plain"), (b"content-length", str(len(body)).encode())],
    })
    await send({"type": "http.response.body", "body": body})


# ---------------------------------------------------------------------------
# The MCP server
# ---------------------------------------------------------------------------


def _caller_from(ctx) -> Caller | None:
    request = getattr(ctx, "request", None)
    scope = getattr(request, "scope", None) or {}
    user = scope.get("user")
    if not isinstance(user, AuthenticatedUser):
        return None
    token = user.access_token
    claims = token.claims or {}
    return Caller(
        user_id=token.subject or "",
        client_name=claims.get("client_name") or "",
        token_id=claims.get("token_id") or "",
    )


def _tool_definition(spec) -> types.Tool:
    if spec.read_only:
        annotations = types.ToolAnnotations(
            title=spec.title, read_only_hint=True, open_world_hint=spec.open_world
        )
    else:
        annotations = types.ToolAnnotations(
            title=spec.title, read_only_hint=False, destructive_hint=True,
            idempotent_hint=False, open_world_hint=True,
        )
    return types.Tool(
        name=spec.name,
        title=spec.title,
        description=spec.description,
        input_schema=spec.input_schema,
        annotations=annotations,
    )


async def _list_tools(ctx, params) -> types.ListToolsResult:
    return types.ListToolsResult(tools=[_tool_definition(spec) for spec in ordered_specs()])


async def _call_tool(ctx, params: types.CallToolRequestParams) -> types.CallToolResult:
    caller = _caller_from(ctx)
    if caller is None:
        # Unreachable behind _require_bearer; answered rather than raised.
        return types.CallToolResult(
            content=[types.TextContent(text=f"{env_line()}\nSign in to use the admin connector.")],
            is_error=True,
        )
    outcome, text = await run_tool(params.name, dict(params.arguments or {}), caller)
    content = [types.TextContent(text=text), *outcome.blocks]
    return types.CallToolResult(content=content, is_error=outcome.is_error)


def _tool_schema(name):
    spec = REGISTRY.get(name)
    return spec.input_schema if spec is not None else None


def build_server() -> Server:
    return Server(
        f"Goatza ({conf.env_label()})",
        version=SERVER_VERSION,
        instructions=INSTRUCTIONS.format(ENV=conf.env_upper()),
        get_tool_input_schema=_tool_schema,
        on_list_tools=_list_tools,
        on_call_tool=_call_tool,
    )


def _security_settings() -> TransportSecuritySettings:
    hosts = ["localhost", "localhost:*", "127.0.0.1", "127.0.0.1:*"]
    if conf.public_host():
        hosts.insert(0, conf.public_host())
    origins = ["http://localhost:*", "http://127.0.0.1:*"]
    if conf.public_url():
        origins.insert(0, conf.issuer())
    origins += [f"https://{host}" for host in conf.redirect_hosts()]
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True, allowed_hosts=hosts, allowed_origins=origins
    )


def build_manager() -> StreamableHTTPSessionManager:
    return StreamableHTTPSessionManager(
        app=build_server(),
        json_response=True,
        stateless=True,
        security_settings=_security_settings(),
    )


# ---------------------------------------------------------------------------
# Starting the session manager without lifespan events
# ---------------------------------------------------------------------------
#
# The SDK's session manager only serves requests while its ``run()`` context
# is open: ``handle_request`` otherwise raises
#     RuntimeError("Task group is not initialized. Make sure to use run().")
# The SDK expects an ASGI *lifespan* startup event to open it, but Daphne —
# production's server, "daphne -v 0 … core.asgi:application" — never sends
# lifespan events. So the first /mcp request on an event loop starts ONE
# long-lived background task that holds ``async with manager.run()`` open for
# the life of the process, and every request waits for it to be open. An
# asyncio.Lock makes it start once even when the first requests arrive
# together. ``run()`` can only be entered once per manager, so a manager whose
# holder task died is replaced by a new one.
#
# Kept per event loop: Daphne has one, but tests and async_to_sync make a
# loop per call, and a task group belongs to the loop it was made on.


class _LoopState:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.manager = None
        self.task = None

    def live(self):
        return self.manager is not None and self.task is not None and not self.task.done()


_states = weakref.WeakKeyDictionary()
_states_guard = threading.Lock()


def _state_for(loop) -> _LoopState:
    with _states_guard:
        state = _states.get(loop)
        if state is None:
            state = _states[loop] = _LoopState()
        return state


async def _running_manager() -> StreamableHTTPSessionManager:
    loop = asyncio.get_running_loop()
    state = _state_for(loop)
    if state.live():
        return state.manager
    async with state.lock:
        if state.live():
            return state.manager
        manager = build_manager()
        opened = asyncio.Event()

        async def hold():
            async with manager.run():
                opened.set()
                await asyncio.Event().wait()  # open until the process ends

        task = loop.create_task(hold(), name="admin-mcp-session-manager")
        waiter = loop.create_task(opened.wait())
        await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
        if not opened.is_set():
            waiter.cancel()
            task.result()  # raises the reason it could not start
            raise RuntimeError("The MCP session manager stopped while starting.")
        state.manager, state.task = manager, task
        return manager


# ---------------------------------------------------------------------------
# The ASGI app
# ---------------------------------------------------------------------------


async def _require_bearer(scope, receive, send):
    if not isinstance(scope.get("user"), AuthenticatedUser):
        await _unauthorized(scope, send)
        return
    manager = await _running_manager()
    await manager.handle_request(scope, receive, send)


_authenticated = AuthenticationMiddleware(
    _require_bearer, backend=BearerAuthBackend(DjangoTokenVerifier())
)


async def application(scope, receive, send):
    """The /mcp ASGI app (http only)."""
    if scope.get("type") != "http" or not conf.enabled():
        await _not_found(send)
        return
    await _authenticated(scope, receive, send)


def is_mcp_path(path) -> bool:
    return path in ("/mcp", "/mcp/")
