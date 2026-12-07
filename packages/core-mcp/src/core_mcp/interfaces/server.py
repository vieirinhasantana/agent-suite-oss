"""Dual-transport (stdio + Streamable HTTP) MCP server wrapper (supports mcp 2.x & 1.x)."""

from __future__ import annotations

import functools
import inspect
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette

from core_mcp.domain.auth import (
    OAuthProtectedResourceMetadata,
    current_auth_context,
    get_current_auth,
    has_required_scopes,
    resolve_auth_from_env,
    validate_tool_signature,
)
from core_mcp.domain.ports import TokenVerifier
from core_mcp.interfaces.middleware import MCPAuthMiddleware

try:
    from mcp.server.mcpserver import MCPServer as _BaseMCPServer

    _MCP_V2 = True
except ImportError:  # pragma: no cover - fallback for mcp < 2.0
    from mcp.server.fastmcp import FastMCP as _BaseMCPServer  # type: ignore[attr-defined,no-redef]

    _MCP_V2 = False


def _wrap_with_scope_guard(
    fn: Callable[..., Any], required_scopes: Sequence[str]
) -> Callable[..., Any]:
    scopes = tuple(required_scopes)
    if not scopes:
        return fn

    if inspect.iscoroutinefunction(fn):

        @functools.wraps(fn)
        async def async_guarded(*args: Any, **kwargs: Any) -> Any:
            if not has_required_scopes(get_current_auth(), scopes):
                raise PermissionError(f"Missing required MCP tool scopes: {list(scopes)}")
            return await fn(*args, **kwargs)

        return async_guarded

    @functools.wraps(fn)
    def sync_guarded(*args: Any, **kwargs: Any) -> Any:
        if not has_required_scopes(get_current_auth(), scopes):
            raise PermissionError(f"Missing required MCP tool scopes: {list(scopes)}")
        return fn(*args, **kwargs)

    return sync_guarded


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
        enable_dns_rebinding_protection: bool = False,
        allowed_hosts: Sequence[str] = (),
        allowed_origins: Sequence[str] = (),
        token_verifier: TokenVerifier | None = None,
        require_auth: bool = False,
        oauth_metadata: OAuthProtectedResourceMetadata | None = None,
        required_scopes: Sequence[str] = (),
        protected_paths: Sequence[str] | None = None,
    ) -> None:
        self.name = name
        self._streamable_http_path = streamable_http_path
        self._json_response = json_response
        self._stateless_http = stateless_http
        self._token_verifier = token_verifier
        self._require_auth = require_auth
        self.oauth_metadata = oauth_metadata
        self._required_scopes = tuple(required_scopes)
        if protected_paths is None:
            self._protected_paths: tuple[str, ...] = (streamable_http_path,)
        else:
            seen: list[str] = [streamable_http_path]
            for path in protected_paths:
                if path not in seen:
                    seen.append(path)
            self._protected_paths = tuple(seen)
        self._transport_security = transport_security or TransportSecuritySettings(
            enable_dns_rebinding_protection=enable_dns_rebinding_protection,
            allowed_hosts=list(allowed_hosts),
            allowed_origins=list(allowed_origins),
        )
        if _MCP_V2:
            self._mcp: Any = _BaseMCPServer(name=name, instructions=instructions)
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
        assert self._streamable_app is not None
        return self._streamable_app

    def tool(self, *args: Any, **kwargs: Any) -> Callable[..., Any]:
        """Register an MCP tool after verifying its signature exposes no auth args."""
        tool_scopes: Sequence[str] = kwargs.pop("required_scopes", ())
        if len(args) == 1 and callable(args[0]) and not kwargs:
            fn = args[0]
            validate_tool_signature(fn)
            wrapped = _wrap_with_scope_guard(fn, tool_scopes)
            return self._mcp.tool()(wrapped)  # type: ignore[no-any-return]

        def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            validate_tool_signature(fn)
            wrapped = _wrap_with_scope_guard(fn, tool_scopes)
            return self._mcp.tool(*args, **kwargs)(wrapped)  # type: ignore[no-any-return]

        return decorator

    def resource(self, *args: Any, **kwargs: Any) -> Callable[..., Any]:
        """Register an MCP resource on the underlying MCP server instance."""
        return self._mcp.resource(*args, **kwargs)  # type: ignore[no-any-return]

    def prompt(self, *args: Any, **kwargs: Any) -> Callable[..., Any]:
        """Register an MCP prompt on the underlying MCP server instance."""
        return self._mcp.prompt(*args, **kwargs)  # type: ignore[no-any-return]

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
            self._mcp.settings.host = host
            self._mcp.settings.port = port
            self._mcp.run(transport="streamable-http")

    def attach_to_fastapi(self, app: FastAPI) -> None:
        """Attach Streamable HTTP MCP routes directly to a FastAPI app without Mount redirects."""
        if self._attached:
            return
        sub_app = self._get_or_create_streamable_app()
        app.router.routes.extend(sub_app.routes)
        metadata_url = (
            f"{self.oauth_metadata.resource.rstrip('/')}/.well-known/oauth-protected-resource"
            if self.oauth_metadata is not None
            else None
        )
        app.add_middleware(
            MCPAuthMiddleware,
            token_verifier=self._token_verifier,
            require_auth=self._require_auth,
            protected_paths=self._protected_paths,
            resource_metadata_url=metadata_url,
            required_scopes=self._required_scopes,
        )
        self._attached = True

    @asynccontextmanager
    async def session_lifespan(self) -> AsyncIterator[None]:
        """Manage StreamableHTTPSessionManager lifecycle within FastAPI lifespan."""
        self._get_or_create_streamable_app()
        async with self._mcp.session_manager.run():
            yield
