"""agent-suite-core-mcp public API."""

from core_mcp.domain.auth import (
    DEFAULT_FORBIDDEN_AGENT_ENV_SUFFIXES,
    FORBIDDEN_AGENT_RUNTIME_ENV_KEYS,
    FORBIDDEN_AUTH_ARG_NAMES,
    MCPAuthContext,
    OAuthProtectedResourceMetadata,
    current_auth_context,
    get_current_auth,
    has_required_scopes,
    resolve_auth_from_env,
    resolve_auth_from_headers,
    validate_admin_secret,
    validate_agent_runtime_env,
    validate_tool_signature,
    verify_admin_bearer_token,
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
    AdminSecretMiddleware,
    MaxBodySizeMiddleware,
    RateLimitMiddleware,
    SecurityHeadersMiddleware,
    is_admin_authenticated,
)
from core_mcp.interfaces.middleware import MCPAuthMiddleware
from core_mcp.interfaces.server import DualTransportMCPServer

__all__ = [
    "AdminSecretMiddleware",
    "CompositeTokenVerifier",
    "DEFAULT_FORBIDDEN_AGENT_ENV_SUFFIXES",
    "DualTransportMCPServer",
    "FORBIDDEN_AGENT_RUNTIME_ENV_KEYS",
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
    "is_admin_authenticated",
    "resolve_auth_from_env",
    "resolve_auth_from_headers",
    "validate_admin_secret",
    "validate_agent_runtime_env",
    "validate_tool_signature",
    "verify_admin_bearer_token",
]
