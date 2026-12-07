"""Domain ports for MCP credential and token verification."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from core_mcp.domain.auth import MCPAuthContext


@runtime_checkable
class TokenVerifier(Protocol):
    """Async credential verifier returning an authenticated MCPAuthContext or None."""

    async def verify_token(self, token: str) -> MCPAuthContext | None: ...
