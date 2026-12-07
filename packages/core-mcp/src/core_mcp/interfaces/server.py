"""Dual-transport (stdio + Streamable HTTP) MCP server wrapper (supports mcp 2.x & 1.x)."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette

from core_mcp.domain.auth import (
    current_auth_context,
    resolve_auth_from_env,
    validate_tool_signature,
)
from core_mcp.interfaces.middleware import MCPAuthMiddleware

try:
    from mcp.server.mcpserver import MCPServer as _BaseMCPServer

    _MCP_V2 = True
except ImportError:  # pragma: no cover - fallback for mcp < 2.0
    from mcp.server.fastmcp import FastMCP as _BaseMCPServer  # type: ignore[no-redef]

    _MCP_V2 = False


class DualTransportMCPServer:
    """Standard wrapper around MCPServer/FastMCP supporting stdio and FastAPI Streamable HTTP."""

    def __init__(
        self,
        name: str,
        *,
        instructions: str | None = None,
        streamable_http_path: str = "/mcp",
        json_response: bool = True,
        stateless_http: bool = True,
        transport_security: TransportSecuritySettings | None = None,
    ) -> None:
        self.name = name
        self._streamable_http_path = streamable_http_path
        self._json_response = json_response
        self._stateless_http = stateless_http
        self._transport_security = transport_security or TransportSecuritySettings(
            enable_dns_rebinding_protection=False
        )
        if _MCP_V2:
            self._mcp = _BaseMCPServer(name=name, instructions=instructions)
        else:  # pragma: no cover
            self._mcp = _BaseMCPServer(  # type: ignore[call-arg]
                name=name,
                instructions=instructions,
                streamable_http_path=streamable_http_path,
                json_response=json_response,
                stateless_http=stateless_http,
                transport_security=self._transport_security,
            )
        self._streamable_app: Starlette | None = None
        self._attached = False

    @property
    def fastmcp(self) -> Any:
        """Expose the underlying MCPServer (or FastMCP) instance."""
        return self._mcp

    def _get_or_create_streamable_app(self) -> Starlette:
        if self._streamable_app is None:
            if _MCP_V2:
                self._streamable_app = self._mcp.streamable_http_app(
                    streamable_http_path=self._streamable_http_path,
                    json_response=self._json_response,
                    stateless_http=self._stateless_http,
                    transport_security=self._transport_security,
                )
            else:  # pragma: no cover
                self._streamable_app = self._mcp.streamable_http_app()
        return self._streamable_app

    def tool(self, *args: Any, **kwargs: Any) -> Callable[..., Any]:
        """Register an MCP tool after verifying its signature exposes no auth args."""
        if len(args) == 1 and callable(args[0]) and not kwargs:
            fn = args[0]
            validate_tool_signature(fn)
            return self._mcp.tool()(fn)

        def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            validate_tool_signature(fn)
            return self._mcp.tool(*args, **kwargs)(fn)

        return decorator

    def resource(self, *args: Any, **kwargs: Any) -> Callable[..., Any]:
        """Register an MCP resource on the underlying MCP server instance."""
        return self._mcp.resource(*args, **kwargs)

    def prompt(self, *args: Any, **kwargs: Any) -> Callable[..., Any]:
        """Register an MCP prompt on the underlying MCP server instance."""
        return self._mcp.prompt(*args, **kwargs)

    def run_stdio(self, *, env_prefix: str = "AGENT_SUITE_") -> None:
        """Run the MCP server over stdio with auth populated from environment variables."""
        ctx = resolve_auth_from_env(prefix=env_prefix)
        token = current_auth_context.set(ctx)
        try:
            self._mcp.run(transport="stdio")
        finally:
            current_auth_context.reset(token)

    def run_http(self, *, host: str = "127.0.0.1", port: int = 8000) -> None:
        """Run the standalone Streamable HTTP server."""
        if _MCP_V2:
            self._mcp.run(
                transport="streamable-http",
                host=host,
                port=port,
                streamable_http_path=self._streamable_http_path,
                json_response=self._json_response,
                stateless_http=self._stateless_http,
                transport_security=self._transport_security,
            )
        else:  # pragma: no cover
            self._mcp.settings.host = host  # type: ignore[attr-defined]
            self._mcp.settings.port = port  # type: ignore[attr-defined]
            self._mcp.run(transport="streamable-http")

    def attach_to_fastapi(self, app: FastAPI) -> None:
        """Attach Streamable HTTP MCP routes directly to a FastAPI app without Mount redirects."""
        if self._attached:
            return
        sub_app = self._get_or_create_streamable_app()
        app.router.routes.extend(sub_app.routes)
        app.add_middleware(MCPAuthMiddleware)
        self._attached = True

    @asynccontextmanager
    async def session_lifespan(self) -> AsyncIterator[None]:
        """Manage StreamableHTTPSessionManager lifecycle within FastAPI lifespan."""
        self._get_or_create_streamable_app()
        async with self._mcp.session_manager.run():
            yield
