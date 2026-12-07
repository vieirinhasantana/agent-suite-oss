"""Pure out-of-band authentication domain rules for MCP tools."""

from __future__ import annotations

import inspect
import os
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from typing import Any, Literal

from pydantic import BaseModel

FORBIDDEN_AUTH_ARG_NAMES: frozenset[str] = frozenset(
    {
        "api_key",
        "bearer_token",
        "authorization",
        "access_token",
        "secret_key",
        "auth_token",
    }
)


class MCPAuthContext(BaseModel):
    """Caller identity resolved from environment (stdio) or HTTP headers."""

    agent_id: str | None = None
    org_id: str | None = None
    api_key: str | None = None
    bearer_token: str | None = None
    transport: Literal["stdio", "streamable-http"] = "stdio"


current_auth_context: ContextVar[MCPAuthContext | None] = ContextVar(
    "agent_suite_mcp_auth_context", default=None
)


def get_current_auth() -> MCPAuthContext | None:
    """Return the active MCPAuthContext for the current request or stdio session."""
    return current_auth_context.get()


def resolve_auth_from_env(prefix: str = "AGENT_SUITE_") -> MCPAuthContext:
    """Resolve auth context from process environment variables for stdio transport."""
    return MCPAuthContext(
        agent_id=os.environ.get(f"{prefix}AGENT_ID") or None,
        org_id=os.environ.get(f"{prefix}ORG_ID") or None,
        api_key=os.environ.get(f"{prefix}API_KEY") or None,
        bearer_token=os.environ.get(f"{prefix}BEARER_TOKEN") or None,
        transport="stdio",
    )


def resolve_auth_from_headers(headers: Mapping[str, str]) -> MCPAuthContext:
    """Resolve auth context from HTTP headers (case-insensitive) for Streamable HTTP."""
    normalized = {k.lower(): v for k, v in headers.items()}
    auth_header = normalized.get("authorization", "")
    bearer: str | None = None
    if auth_header.lower().startswith("bearer "):
        bearer = auth_header[7:].strip() or None

    return MCPAuthContext(
        agent_id=normalized.get("x-agent-id") or None,
        org_id=normalized.get("x-org-id") or None,
        api_key=normalized.get("x-api-key") or None,
        bearer_token=bearer,
        transport="streamable-http",
    )


def validate_tool_signature(fn: Callable[..., Any]) -> None:
    """Ensure MCP tool functions never accept credentials as tool arguments."""
    sig = inspect.signature(fn)
    bad = [name for name in sig.parameters if name.lower() in FORBIDDEN_AUTH_ARG_NAMES]
    if bad:
        raise ValueError(
            f"MCP tool {fn.__name__!r} must not declare credential parameters {bad}; "
            "use headers or environment variables via get_current_auth() instead."
        )
