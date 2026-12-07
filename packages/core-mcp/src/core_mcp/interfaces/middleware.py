"""ASGI middleware resolving per-request MCP auth context from HTTP headers."""

from __future__ import annotations

from starlette.types import ASGIApp, Receive, Scope, Send

from core_mcp.domain.auth import current_auth_context, resolve_auth_from_headers


class MCPAuthMiddleware:
    """Pure ASGI middleware extracting auth context from HTTP headers per request."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in scope.get("headers", [])
        }
        ctx = resolve_auth_from_headers(headers)
        token = current_auth_context.set(ctx)
        try:
            await self.app(scope, receive, send)
        finally:
            current_auth_context.reset(token)
