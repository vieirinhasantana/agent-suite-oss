"""agent-suite-core-mcp public API."""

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
from core_mcp.infrastructure.verifiers import (
    CompositeTokenVerifier,
    MLDSAJWTVerifier,
    OAuth2IntrospectionVerifier,
    StaticAPIKeyVerifier,
    build_mcp_token_verifier,
)
from core_mcp.interfaces.dual import create_dual_protocol_app
from core_mcp.interfaces.hardening import (
    MaxBodySizeMiddleware,
    RateLimitMiddleware,
    SecurityHeadersMiddleware,
)
from core_mcp.interfaces.middleware import MCPAuthMiddleware
from core_mcp.interfaces.server import DualTransportMCPServer

__all__ = [
    "CompositeTokenVerifier",
    "DualTransportMCPServer",
    "FORBIDDEN_AUTH_ARG_NAMES",
    "MCPAuthContext",
    "MCPAuthMiddleware",
    "MLDSAJWTVerifier",
    "MaxBodySizeMiddleware",
    "OAuth2IntrospectionVerifier",
    "OAuthProtectedResourceMetadata",
    "RateLimitMiddleware",
    "SecurityHeadersMiddleware",
    "StaticAPIKeyVerifier",
    "TokenVerifier",
    "build_mcp_token_verifier",
    "create_dual_protocol_app",
    "current_auth_context",
    "get_current_auth",
    "has_required_scopes",
    "resolve_auth_from_env",
    "resolve_auth_from_headers",
    "validate_tool_signature",
]
