"""HTTP/FastAPI delivery interfaces for agent-suite-core-mcp."""

from core_mcp.interfaces.dual import create_dual_protocol_app
from core_mcp.interfaces.middleware import MCPAuthMiddleware
from core_mcp.interfaces.server import DualTransportMCPServer

__all__ = [
    "DualTransportMCPServer",
    "MCPAuthMiddleware",
    "create_dual_protocol_app",
]
