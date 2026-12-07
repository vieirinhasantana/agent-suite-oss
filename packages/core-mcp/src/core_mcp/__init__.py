"""agent-suite-core-mcp public API."""

from core_mcp.domain.auth import (
    FORBIDDEN_AUTH_ARG_NAMES,
    MCPAuthContext,
    current_auth_context,
    get_current_auth,
    resolve_auth_from_env,
    resolve_auth_from_headers,
    validate_tool_signature,
)
from core_mcp.interfaces.dual import create_dual_protocol_app
from core_mcp.interfaces.middleware import MCPAuthMiddleware
from core_mcp.interfaces.server import DualTransportMCPServer

__all__ = [
    "DualTransportMCPServer",
    "FORBIDDEN_AUTH_ARG_NAMES",
    "MCPAuthContext",
    "MCPAuthMiddleware",
    "create_dual_protocol_app",
    "current_auth_context",
    "get_current_auth",
    "resolve_auth_from_env",
    "resolve_auth_from_headers",
    "validate_tool_signature",
]
