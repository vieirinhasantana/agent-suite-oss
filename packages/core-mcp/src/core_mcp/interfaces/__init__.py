"""HTTP/FastAPI delivery interfaces for agent-suite-core-mcp."""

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
    "DualTransportMCPServer",
    "MCPAuthMiddleware",
    "MaxBodySizeMiddleware",
    "RateLimitMiddleware",
    "SecurityHeadersMiddleware",
    "create_dual_protocol_app",
    "is_admin_authenticated",
]
