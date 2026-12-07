"""Domain exports for core_mcp."""

from core_mcp.domain.auth import (
    FORBIDDEN_AUTH_ARG_NAMES,
    MCPAuthContext,
    OAuthProtectedResourceMetadata,
    current_auth_context,
    get_current_auth,
    has_required_scopes,
    resolve_auth_from_env,
    resolve_auth_from_headers,
    validate_tool_signature,
)
from core_mcp.domain.ports import TokenVerifier

__all__ = [
    "FORBIDDEN_AUTH_ARG_NAMES",
    "MCPAuthContext",
    "OAuthProtectedResourceMetadata",
    "TokenVerifier",
    "current_auth_context",
    "get_current_auth",
    "has_required_scopes",
    "resolve_auth_from_env",
    "resolve_auth_from_headers",
    "validate_tool_signature",
]
